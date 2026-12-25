from __future__ import annotations

import base64
import contextlib
import importlib.util
import hashlib
import copy
import datetime as dt
import errno
import io
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import time
import types
import unittest
import zipfile
from unittest import mock

import yaml
import jsonschema


SCRIPT = pathlib.Path(__file__).parents[1] / "scripts/run-canonical-update-promotion.py"
SPEC = importlib.util.spec_from_file_location("run_canonical_update_promotion_test_module", SCRIPT)
assert SPEC and SPEC.loader
RUNNER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUNNER)
PR_SPEC = importlib.util.spec_from_file_location(
    "canonical_update_pr_refresh_test_module",
    pathlib.Path(__file__).parents[1] / "scripts/canonical_update_pr.py",
)
assert PR_SPEC and PR_SPEC.loader
PR_HELPER = importlib.util.module_from_spec(PR_SPEC)
PR_SPEC.loader.exec_module(PR_HELPER)
CI_SPEC = importlib.util.spec_from_file_location(
    "canonical_update_ci_recovery_test_module",
    pathlib.Path(__file__).parents[1] / "scripts/canonical_update_ci.py",
)
assert CI_SPEC and CI_SPEC.loader
CI_HELPER = importlib.util.module_from_spec(CI_SPEC)
CI_SPEC.loader.exec_module(CI_HELPER)


class DynamicHelperLoadingTests(unittest.TestCase):
    def test_production_loader_imports_dataclass_helper_in_fresh_interpreter(self) -> None:
        helper_path = SCRIPT.parents[1] / "scripts/refresh-canonical-snapshot-evidence.py"
        code = """
import pathlib
import sys
runner_spec = __import__('importlib.util', fromlist=['spec_from_file_location']).spec_from_file_location('promotion_runner', sys.argv[1])
runner = __import__('importlib.util', fromlist=['module_from_spec']).module_from_spec(runner_spec)
sys.modules[runner_spec.name] = runner
runner_spec.loader.exec_module(runner)
helper = runner.load_module(pathlib.Path(sys.argv[2]), 'fresh_refresh_canonical_snapshot_evidence')
assert sys.modules[helper.__name__] is helper
command = helper.SourceCommand(('python3', 'scripts/validate-diagnostic-publication.py'), pathlib.Path('.'))
assert command.label == 'python3 scripts/validate-diagnostic-publication.py'
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", code, str(SCRIPT), str(helper_path)],
            text=True,
            capture_output=True,
            check=False,
            env={**__import__("os").environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_failed_dynamic_import_restores_previous_module_binding(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = pathlib.Path(raw) / "broken_helper.py"
            name = "broken_helper_rollback_test"
            previous = types.SimpleNamespace(marker="previous")
            path.write_text(
                "import sys\n"
                "assert sys.modules[__name__] is not None\n"
                "raise RuntimeError('intentional import failure')\n",
                encoding="utf-8",
            )
            sys.modules[name] = previous
            try:
                with self.assertRaisesRegex(RuntimeError, "intentional import failure"):
                    RUNNER.load_module(path, name)
                self.assertIs(sys.modules[name], previous)
            finally:
                sys.modules.pop(name, None)

    def test_failed_dynamic_import_removes_new_module_binding(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = pathlib.Path(raw) / "broken_helper.py"
            name = "broken_helper_new_binding_test"
            path.write_text("raise RuntimeError('intentional import failure')\n", encoding="utf-8")
            sys.modules.pop(name, None)
            with self.assertRaisesRegex(RuntimeError, "intentional import failure"):
                RUNNER.load_module(path, name)
            self.assertNotIn(name, sys.modules)


class PublicationAcknowledgementWorkflowDependencyTests(unittest.TestCase):
    def test_real_receipt_path_installs_yaml_before_runner_invocation(self) -> None:
        workflow_path = SCRIPT.parents[1] / ".github/workflows/canonical-update-publication-ack.yml"
        workflow = yaml.load(workflow_path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        steps = workflow["jobs"]["reconcile"]["steps"]
        install_index, install_step = next(
            (index, step) for index, step in enumerate(steps)
            if step.get("name") == "Install publication acknowledgement dependencies"
        )
        runner_index, runner_step = next(
            (index, step) for index, step in enumerate(steps)
            if "scripts/recover-canonical-publication-ack.py --repository-root ." in step.get("run", "")
        )

        self.assertEqual(
            shlex.split(install_step["run"]),
            ["python", "-m", "pip", "install", "--disable-pip-version-check", "jsonschema", "PyYAML==6.0.2"],
        )
        self.assertLess(install_index, runner_index)
        self.assertEqual(
            runner_step.get("env", {}).get("GITHUB_EVENT_NAME"),
            "${{ github.event_name }}",
        )
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "57 * * * *"}])
        self.assertEqual(workflow["concurrency"]["group"], "canonical-update-publication-ack")
        self.assertFalse(workflow["concurrency"]["cancel-in-progress"] == "true")


class GiraFinishReviewPolicyTests(unittest.TestCase):
    def test_explicit_none_and_required_values_are_configured(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            (root / ".gira").mkdir()
            config = root / ".gira/config.yaml"
            for value in (
                "none",
                "required",
                "required_or_recorded_independent",
                "  NONE  ",
                " Required ",
                "  REQUIRED_OR_RECORDED_INDEPENDENT  ",
            ):
                config.write_text(f"finish_review_policy: {value!r}\n", encoding="utf-8")
                self.assertEqual(RUNNER.finish_review_policy_status(root), "configured", value)

    def test_missing_nested_duplicate_malformed_and_unsupported_values_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            (root / ".gira").mkdir()
            config = root / ".gira/config.yaml"
            for contents in (
                "profiles:\n  default:\n    finish_review_policy: none\n",
                "finish_review_policy: none\nfinish_review_policy: required\n",
                "finish_review_policy: configured\n",
                "finish_review_policy: 0\n",
                "finish_review_policy: [none\n",
            ):
                config.write_text(contents, encoding="utf-8")
                self.assertEqual(RUNNER.finish_review_policy_status(root), "unconfigured", contents)

    def test_repository_none_policy_does_not_add_blocker_on_pr_readback(self) -> None:
        repository_root = SCRIPT.parents[1]
        policy_status = RUNNER.finish_review_policy_status(repository_root)
        self.assertEqual(policy_status, "configured")

        candidate = {
            "repository": "StatPan/datapan-registry",
            "source_id": "data_go_kr",
            "scope": "aggregate_supported_catalog",
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "manifest_sha256": "c" * 64,
            "registry_path": "data/data-go-kr.registry.json",
            "registry_bytes": 123,
            "registry_sha256": "d" * 64,
            "composition_receipt_sha256": "e" * 64,
            "generation_id": "finish-policy-none-test",
        }
        owner = PR_HELPER.owner_id(candidate["repository"], candidate["source_id"], candidate["scope"])
        body = PR_HELPER.render_pr_body(candidate, owner, 652)
        receipt = {
            "status": "prepared",
            "candidate": candidate,
            "checks": {"finish_review_policy": policy_status},
            "ownership": {
                "owner_id": owner,
                "branch": PR_HELPER.automation_branch(candidate, "create"),
                "expected_head_sha": candidate["head_sha"],
                "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                "body": body,
            },
            "pr": {"number": 0, "url": "", "state": "missing", "merge_commit_sha": None},
            "acknowledgements": [],
            "blockers": [],
        }

        observed = PR_HELPER.record_pr_readback(
            receipt,
            {
                "number": 77,
                "url": "https://github.com/StatPan/datapan-registry/pull/77",
                "body": body,
                "headRefName": receipt["ownership"]["branch"],
                "headRefOid": candidate["head_sha"],
                "baseRefName": "main",
                "state": "MERGED",
                "mergeCommit": {"oid": "f" * 40},
            },
            observed_at="2026-10-03T00:00:00Z",
            run_url="https://github.com/StatPan/datapan-registry/actions/runs/123/attempts/1",
        )

        self.assertEqual(observed["status"], "merged")
        self.assertEqual(observed["checks"]["finish_review_policy"], "configured")
        self.assertNotIn("finish_review_policy_unconfigured", observed["blockers"])


class CandidateIssueReuseTests(unittest.TestCase):
    repository = "StatPan/datapan-registry"
    candidate = {"source_id": "data_go_kr", "scope": "aggregate_supported_catalog", "generation_id": "generation-1"}

    def issue(self, number: int, state: str, owner: str, generation: str = "generation-1") -> dict:
        marker = RUNNER.issue_marker(owner, generation)
        return {"number": number, "state": state, "body": f"{marker}\n\nOwned issue.\n", "url": f"https://github.com/StatPan/datapan-registry/issues/{number}"}

    def test_closed_history_and_one_open_issue_reuse_default_and_durable_paths(self) -> None:
        owner = PR_HELPER.owner_id(self.repository, self.candidate["source_id"], self.candidate["scope"])
        closed = self.issue(101, "CLOSED", owner)
        opened = self.issue(102, "OPEN", owner)
        with mock.patch.object(RUNNER, "gh_json", return_value=[closed, opened]):
            self.assertEqual(RUNNER.ensure_candidate_issue(pathlib.Path("."), self.repository, self.candidate, owner), (102, opened["url"]))
        with mock.patch.object(RUNNER, "gh_json", side_effect=[[closed, opened], opened]):
            self.assertEqual(RUNNER.ensure_candidate_issue(pathlib.Path("."), self.repository, self.candidate, owner, 102), (102, opened["url"]))

    def test_many_closed_issues_and_one_open_issue_do_not_block_reuse(self) -> None:
        owner = PR_HELPER.owner_id(self.repository, self.candidate["source_id"], self.candidate["scope"])
        rows = [self.issue(number, "CLOSED", owner) for number in (101, 99, 97)] + [self.issue(102, "OPEN", owner)]
        with mock.patch.object(RUNNER, "gh_json", return_value=rows):
            number, _ = RUNNER.ensure_candidate_issue(pathlib.Path("."), self.repository, self.candidate, owner)
        self.assertEqual(number, 102)

    def test_lost_create_response_recovers_new_open_issue_around_closed_history(self) -> None:
        owner = PR_HELPER.owner_id(self.repository, self.candidate["source_id"], self.candidate["scope"])
        closed = self.issue(101, "CLOSED", owner)
        opened = self.issue(102, "OPEN", owner)
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            with mock.patch.object(RUNNER, "gh_json", side_effect=[[closed], [closed, opened]]), \
                 mock.patch.object(RUNNER, "command", return_value=subprocess.CompletedProcess([], 0, "", "")):
                self.assertEqual(RUNNER.ensure_candidate_issue(root, self.repository, self.candidate, owner), (102, opened["url"]))

    def test_two_open_issues_and_explicit_closed_or_foreign_issue_fail_closed(self) -> None:
        owner = PR_HELPER.owner_id(self.repository, self.candidate["source_id"], self.candidate["scope"])
        opened_a, opened_b = self.issue(102, "OPEN", owner), self.issue(103, "OPEN", owner)
        with mock.patch.object(RUNNER, "gh_json", return_value=[opened_a, opened_b]):
            with self.assertRaisesRegex(RUNNER.PromotionError, "duplicate_candidate_issues"):
                RUNNER.ensure_candidate_issue(pathlib.Path("."), self.repository, self.candidate, owner)

        closed = self.issue(101, "CLOSED", owner)
        with mock.patch.object(RUNNER, "gh_json", side_effect=[[closed], closed]):
            with self.assertRaisesRegex(RUNNER.PromotionError, "closed or no longer owned"):
                RUNNER.ensure_candidate_issue(pathlib.Path("."), self.repository, self.candidate, owner, 101)

        foreign = {"number": 104, "state": "OPEN", "body": "human issue body", "url": "https://github.com/StatPan/datapan-registry/issues/104"}
        with mock.patch.object(RUNNER, "gh_json", side_effect=[[closed], foreign]):
            with self.assertRaisesRegex(RUNNER.PromotionError, "closed or no longer owned"):
                RUNNER.ensure_candidate_issue(pathlib.Path("."), self.repository, self.candidate, owner, 104)


class CandidateStagingTests(unittest.TestCase):
    def git(self, root: pathlib.Path, *args: str) -> str:
        return subprocess.run(("git", *args), cwd=root, check=True, text=True, capture_output=True).stdout

    def repository(self, root: pathlib.Path) -> None:
        self.git(root, "init", "-q")
        self.git(root, "config", "user.name", "Test")
        self.git(root, "config", "user.email", "test@example.invalid")
        (root / ".gitignore").write_text(".datapan/\n", encoding="utf-8")
        (root / "data").mkdir()
        (root / "data/data-go-kr.registry.json").write_text("old\n", encoding="utf-8")
        (root / "manifest.json").write_text("{}\n", encoding="utf-8")
        (root / "reports").mkdir()
        (root / "reports/catalog-audit.json").write_text("{}\n", encoding="utf-8")
        self.git(root, "add", ".gitignore", "data/data-go-kr.registry.json", "manifest.json", "reports/catalog-audit.json")
        self.git(root, "commit", "-qm", "baseline")

    def candidate_changes(self, root: pathlib.Path) -> None:
        (root / "data/data-go-kr.registry.json").write_text("candidate\n", encoding="utf-8")
        (root / "manifest.json").write_text('{"candidate":true}\n', encoding="utf-8")
        (root / "reports/catalog-audit.json").write_text('{"candidate":true}\n', encoding="utf-8")
        (root / ".datapan").mkdir()
        (root / ".datapan/local-cache.json").write_text("ignored\n", encoding="utf-8")

    def test_stages_only_explicit_generated_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            self.repository(root)
            self.candidate_changes(root)
            paths = RUNNER.stage_candidate_outputs(root, "generation-a")
            self.assertEqual(set(paths), {"data/data-go-kr.registry.json", "manifest.json", "reports/catalog-audit.json"})
            staged = set(self.git(root, "diff", "--cached", "--name-only").splitlines())
            self.assertEqual(staged, set(paths))
            self.assertNotIn(".datapan/local-cache.json", staged)

    def test_unexpected_cache_file_blocks_before_any_staging(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            self.repository(root)
            self.candidate_changes(root)
            cache = root / "scripts/__pycache__/unrelated.cpython-312.pyc"
            cache.parent.mkdir(parents=True)
            cache.write_bytes(b"cache")
            with self.assertRaisesRegex(RUNNER.PromotionError, "outside its explicit output allowlist"):
                RUNNER.stage_candidate_outputs(root, "generation-a")
            self.assertEqual(self.git(root, "diff", "--cached", "--name-only"), "")


class IdleProcessorResultTests(unittest.TestCase):
    def result_dir(self, raw: str, result: dict) -> pathlib.Path:
        directory = pathlib.Path(raw)
        (directory / "upstream-catalogue-processing-result.json").write_text(json.dumps(result), encoding="utf-8")
        return directory

    def test_exact_producer_replay_is_a_verified_no_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            result = {
                "status": "idle", "reason": "exact_producer_delivery_replay",
                "processing_replay": True, "candidate_available": False,
                "source_id": "data_go_kr", "producer_run_id": "36646768289",
                "processor_run_id": "70000000001-2", "processor_artifact_run_id": "70000000001",
            }
            outcome = RUNNER.validate_no_candidate_processor_result(
                self.result_dir(raw, result), repository="StatPan/datapan-registry",
                workflow_run_id="70000000001", workflow_run_attempt="2",
            )
            self.assertEqual(outcome["status"], "no-candidate")
            self.assertEqual(outcome["reason"], "exact_producer_delivery_replay")
            self.assertFalse(outcome["candidate_available"])

    def test_replay_from_another_processor_attempt_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            result = {
                "status": "idle", "reason": "exact_producer_delivery_replay",
                "processing_replay": True, "candidate_available": False,
                "source_id": "data_go_kr", "producer_run_id": "36646768289",
                "processor_run_id": "70000000001-1", "processor_artifact_run_id": "70000000001",
            }
            with self.assertRaisesRegex(RUNNER.PromotionError, "exact processor/source identity"):
                RUNNER.validate_no_candidate_processor_result(
                    self.result_dir(raw, result), repository="StatPan/datapan-registry",
                    workflow_run_id="70000000001", workflow_run_attempt="2",
                )


    def test_idle_artifact_with_unbound_files_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            result = {"status": "idle", "reason": "no_active_generation"}
            directory = self.result_dir(raw, result)
            (directory / "composed-candidate.registry.json").write_text("[]", encoding="utf-8")
            with self.assertRaisesRegex(RUNNER.PromotionError, "only file"):
                RUNNER.validate_no_candidate_processor_result(
                    directory, repository="StatPan/datapan-registry",
                    workflow_run_id="70000000001", workflow_run_attempt="1",
                )


class PublicationReconciliationTests(unittest.TestCase):
    def test_open_pr_merge_metadata_is_replaced_by_the_later_merged_witness(self) -> None:
        fixture_path = pathlib.Path(__file__).parent / "fixtures/canonical-update-promotion/attempt-4-pr-686-pending-recovery.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        journal = copy.deepcopy(fixture["state"])
        original = journal["records"][0]
        open_readback = copy.deepcopy(fixture["pull_request_readback"])
        self.assertEqual(open_readback["state"], "OPEN")
        self.assertIsNotNone(open_readback["mergeCommit"].get("oid"))

        open_observed = PR_HELPER.record_pr_readback(
            copy.deepcopy(original), open_readback,
            observed_at="2026-10-04T12:10:00Z",
            run_url="https://github.com/StatPan/datapan-registry/actions/runs/37200000001/attempts/1",
        )
        journal = PR_HELPER.append_journal_record(
            journal, open_observed, repository=original["candidate"]["repository"],
            observed_at="2026-10-04T12:10:00Z",
        )
        schema = json.loads(
            (pathlib.Path(__file__).parents[1] / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json").read_text(encoding="utf-8")
        )
        PR_HELPER.validate_journal(journal, schema)
        self.assertEqual(journal["records"][0]["pr"]["merge_commit_sha"], open_readback["mergeCommit"]["oid"])

        merged_sha = "f" * 40
        merged_readback = copy.deepcopy(open_readback)
        merged_readback.update({"state": "MERGED", "mergeCommit": {"oid": merged_sha}})
        merged = PR_HELPER.record_pr_readback(
            copy.deepcopy(open_observed), merged_readback,
            observed_at="2026-10-04T12:11:00Z",
            run_url="https://github.com/StatPan/datapan-registry/actions/runs/37200000002/attempts/1",
        )
        journal = PR_HELPER.append_journal_record(
            journal, merged, repository=original["candidate"]["repository"],
            observed_at="2026-10-04T12:11:00Z",
        )
        PR_HELPER.validate_journal(journal, schema)
        stored = journal["records"][0]
        self.assertEqual(stored["status"], "merged")
        self.assertEqual(stored["pr"]["merge_commit_sha"], merged_sha)
        self.assertEqual(stored["acknowledgements"][-1]["status"], "merged")
        self.assertEqual(stored["acknowledgements"][-1]["source_sha"], merged_sha)

        tampered = copy.deepcopy(merged)
        tampered["pr"]["merge_commit_sha"] = "9" * 40
        with self.assertRaisesRegex(PR_HELPER.AdmissionError, "changed the witnessed PR merge commit"):
            PR_HELPER.append_journal_record(
                journal, tampered, repository=original["candidate"]["repository"],
                observed_at="2026-10-04T12:12:00Z",
            )

    def test_runner_persists_the_complete_verified_publication_acknowledgement_chain(self) -> None:
        fixture_path = pathlib.Path(__file__).parent / "fixtures/canonical-update-promotion/attempt-4-pr-686-pending-recovery.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        journal = copy.deepcopy(fixture["state"])
        durable = journal["records"][0]
        candidate = durable["candidate"]
        merge_sha = "f" * 40
        run_url = "https://github.com/StatPan/datapan-registry/actions/runs/37199628001/attempts/1"
        merged_pr = copy.deepcopy(fixture["pull_request_readback"])
        merged_pr.update({"state": "MERGED", "mergeCommit": {"oid": merge_sha}})
        publication_receipt = {
            "schema_version": "datapan.registry-publication-receipt.v1",
            "status": "verified",
            "source_binding": {
                "status": "bound",
                "repository": candidate["repository"],
                "source_sha": merge_sha,
                "manifest_sha256": candidate["manifest_sha256"],
            },
            "publication": {
                "status": "published",
                "dataset": candidate["repository"],
                "payload_revision": "1" * 40,
                "pointer_revision": "2" * 40,
            },
            "anonymous_verification": {
                "status": "verified",
                "dataset": candidate["repository"],
                "revision": "1" * 40,
            },
        }
        schema = json.loads(
            (pathlib.Path(__file__).parents[1] / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json").read_text(encoding="utf-8")
        )
        writes: list[dict] = []
        initial_state_sha = "a" * 40
        state_cas_inputs: list[str] = []
        with tempfile.TemporaryDirectory(prefix="canonical-publication-reconcile-") as raw:
            root = pathlib.Path(raw)
            receipt_path = root / "publication-receipt.json"
            receipt_path.write_text(json.dumps(publication_receipt), encoding="utf-8")

            def persist(
                _root: pathlib.Path,
                _base_sha: str,
                receipt: dict,
                *,
                observed_at: str,
                expected_state_sha: str,
                **_kwargs: object,
            ) -> str:
                nonlocal journal
                self.assertEqual(expected_state_sha, "a" * 40 if not writes else "b" * 40)
                state_cas_inputs.append(expected_state_sha)
                journal = PR_HELPER.append_journal_record(
                    journal, receipt, repository=candidate["repository"], observed_at=observed_at,
                )
                PR_HELPER.validate_journal(journal, schema)
                writes.append(copy.deepcopy(receipt))
                return "b" * 40 if len(writes) == 1 else "c" * 40

            def command(argv: tuple[str, ...], _root: pathlib.Path, **_kwargs: object) -> subprocess.CompletedProcess[str]:
                self.assertEqual(argv, ("git", "rev-parse", "HEAD"))
                return subprocess.CompletedProcess(argv, 0, "8" * 40 + "\n", "")

            with (
                mock.patch.dict(RUNNER.os.environ, {
                    "GITHUB_REPOSITORY": candidate["repository"],
                    "GITHUB_RUN_ID": "37199709258",
                    "GITHUB_RUN_ATTEMPT": "2",
                }),
                mock.patch.object(RUNNER, "load_module", return_value=PR_HELPER),
                mock.patch.object(
                    RUNNER, "load_promotion_journal_snapshot",
                    return_value=(copy.deepcopy(journal), initial_state_sha),
                ),
                mock.patch.object(RUNNER, "gh_pr_readback", return_value=merged_pr),
                mock.patch.object(RUNNER, "command", side_effect=command),
                mock.patch.object(RUNNER, "persist_journal_record", side_effect=persist),
            ):
                RUNNER.reconcile_publication(root, receipt_path)

        self.assertEqual(len(writes), 2)
        self.assertEqual(state_cas_inputs, ["a" * 40, "b" * 40])
        self.assertEqual([receipt["status"] for receipt in writes], ["merged", "read-back-confirmed"])
        stored = journal["records"][0]
        self.assertEqual(stored["status"], "read-back-confirmed")
        self.assertEqual(
            [row["status"] for row in stored["acknowledgements"]],
            ["pending-review", "merged", "publication-pending", "published", "read-back-confirmed"],
        )
        self.assertEqual(stored["acknowledgements"][0], durable["acknowledgements"][0])
        self.assertEqual(stored["pr"]["merge_commit_sha"], merge_sha)

    def test_publication_can_resolve_a_merge_before_hourly_pr_journal_reconciliation(self) -> None:
        # The durable candidate still records the prepared PR/head, while the
        # immutable #592 receipt already names the squash merge commit.
        candidate = {
            "status": "pending-review",
            "candidate": {"head_sha": "a" * 40, "manifest_sha256": "c" * 64},
            "pr": {"number": 42, "state": "open", "merge_commit_sha": None},
        }
        merged_pr = {
            "number": 42,
            "state": "MERGED",
            "headRefOid": "a" * 40,
            "mergeCommit": {"oid": "b" * 40},
        }
        observed_calls = []

        def readback(number: int) -> dict:
            observed_calls.append(number)
            return merged_pr

        selected, observed = RUNNER.select_publication_candidate(
            [candidate], source_sha="b" * 40, readback=readback,
        )
        self.assertIsNot(selected, candidate)
        self.assertEqual(selected, candidate)
        self.assertEqual(observed, merged_pr)
        self.assertEqual(observed_calls, [42])

    def test_publication_requires_one_exact_live_merged_pr_readback(self) -> None:
        candidate = {
            "candidate": {"head_sha": "a" * 40, "manifest_sha256": "c" * 64},
            "pr": {"number": 42},
        }
        open_pr = {"number": 42, "state": "OPEN", "mergeCommit": None}
        with self.assertRaisesRegex(RUNNER.PromotionError, "exactly one merged canonical candidate"):
            RUNNER.select_publication_candidate(
                [candidate], source_sha="b" * 40, readback=lambda _number: open_pr,
            )


class VerifyReleaseRunAdapterTests(unittest.TestCase):
    def run_value(self, attempt: int) -> dict:
        return {
            "id": 123,
            "run_attempt": attempt,
            "path": RUNNER.VERIFY_WORKFLOW_PATH,
            "head_sha": "b" * 40,
        }

    def jobs_value(self, attempt: int) -> dict:
        return {"total_count": 1, "jobs": [{"name": f"verify-attempt-{attempt}"}]}

    def test_jobs_are_read_from_the_exact_attempt_endpoint(self) -> None:
        with mock.patch.object(RUNNER, "github_api_get", side_effect=[
            self.run_value(2), self.jobs_value(2), self.run_value(2),
        ]) as api_get:
            result = RUNNER.read_verify_release_run("StatPan/datapan-registry", 123)

        self.assertEqual(result["run_attempt"], 2)
        self.assertEqual(result["jobs"][0]["name"], "verify-attempt-2")
        self.assertEqual(
            api_get.call_args_list[1].args[0],
            "repos/StatPan/datapan-registry/actions/runs/123/attempts/2/jobs?per_page=100",
        )

    def test_rerun_between_run_and_jobs_reads_retries_on_new_exact_attempt(self) -> None:
        with mock.patch.object(RUNNER, "github_api_get", side_effect=[
            self.run_value(1), self.jobs_value(1), self.run_value(2),
            self.run_value(2), self.jobs_value(2), self.run_value(2),
        ]) as api_get:
            result = RUNNER.read_verify_release_run("StatPan/datapan-registry", 123)

        self.assertEqual(result["run_attempt"], 2)
        self.assertEqual(result["jobs"][0]["name"], "verify-attempt-2")
        self.assertIn("/attempts/1/jobs?", api_get.call_args_list[1].args[0])
        self.assertIn("/attempts/2/jobs?", api_get.call_args_list[4].args[0])

    def test_persistent_rerun_race_fails_closed(self) -> None:
        with mock.patch.object(RUNNER, "github_api_get", side_effect=[
            self.run_value(1), self.jobs_value(1), self.run_value(2),
            self.run_value(2), self.jobs_value(2), self.run_value(3),
        ]):
            with self.assertRaisesRegex(RUNNER.PromotionError, "attempt changed"):
                RUNNER.read_verify_release_run("StatPan/datapan-registry", 123)

    def test_pr_readback_uses_authoritative_base_and_head_repository_fields(self) -> None:
        cli_pr = {
            "number": 652,
            "url": "https://github.com/StatPan/datapan-registry/pull/652",
            "state": "MERGED",
            "body": "owned",
            "headRefName": "automation/canonical-update/data-go-kr-aaaaaaaaaaaa",
            "headRefOid": "b" * 40,
            "baseRefName": "main",
            "mergeCommit": {"oid": "c" * 40},
        }
        rest_pr = {
            "state": "closed",
            "merged": True,
            "merged_at": "2026-10-01T00:00:00Z",
            "base": {
                "sha": "a" * 40,
                "repo": {"full_name": "StatPan/datapan-registry"},
            },
            "head": {
                "sha": "b" * 40,
                "repo": {"full_name": "StatPan/datapan-registry"},
            },
        }
        with (
            mock.patch.object(RUNNER, "gh_json", return_value=cli_pr),
            mock.patch.object(RUNNER, "gh_rest_json", return_value=rest_pr),
        ):
            observed = RUNNER.gh_pr_readback(pathlib.Path("."), "StatPan/datapan-registry", 652)

        self.assertEqual(observed["repository"], "StatPan/datapan-registry")
        self.assertEqual(observed["headRepository"], "StatPan/datapan-registry")
        self.assertEqual(observed["baseRefOid"], "a" * 40)
        self.assertEqual(observed["state"], "MERGED")
        self.assertIs(observed["merged"], True)
        self.assertEqual(observed["mergedAt"], "2026-10-01T00:00:00Z")
        self.assertEqual(observed["mergeCommit"], {"oid": "c" * 40})

    def test_dispatch_request_uses_documented_api_version_header(self) -> None:
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"workflow_run_id":123,"run_url":"https://github.com/StatPan/datapan-registry/actions/runs/123"}'

        with mock.patch.dict(RUNNER.os.environ, {"GITHUB_TOKEN": "test-token"}, clear=False):
            with mock.patch.object(RUNNER.urllib.request, "urlopen", return_value=Response()) as urlopen:
                status, body = RUNNER.github_api_request(
                    "POST", "repos/StatPan/datapan-registry/actions/workflows/verify-release.yml/dispatches",
                    {"ref": "automation/canonical-update/data-go-kr-aaaaaaaaaaaa", "inputs": {"expected_head_sha": "b" * 40}},
                )

        request = urlopen.call_args.args[0]
        self.assertEqual(status, 200)
        self.assertEqual(body["workflow_run_id"], 123)
        self.assertEqual(request.get_header("X-github-api-version"), "2026-03-10")


def _track_processor_composer_cleanup(process: subprocess.Popen[bytes], events: list[str]) -> None:
    """Record parent-side cleanup calls without relying on child signal-handler timing."""
    terminate = process.terminate
    wait = process.wait
    kill = process.kill

    def record_terminate() -> None:
        events.append("terminate")
        terminate()

    def record_wait(*args, **kwargs):
        events.append("wait")
        try:
            return wait(*args, **kwargs)
        except subprocess.TimeoutExpired:
            events.append("wait-timeout")
            raise

    def record_kill() -> None:
        events.append("kill")
        kill()

    process.terminate = record_terminate
    process.wait = record_wait
    process.kill = record_kill


class ProcessorBundleContractTests(unittest.TestCase):
    def test_ready_bundle_requires_eight_bound_outputs_in_frozen_order(self) -> None:
        expected = [
            "composed-candidate.registry.json",
            "ready-scope.registry.json",
            "semantic-diff.json",
            "regeneration-queue.json",
            "quarantine.json",
            "composition-receipt.json",
            "upstream-catalogue-enrichment-evidence.json",
            "upstream-catalogue-processing-result.json",
        ]
        self.assertEqual(list(RUNNER.REQUIRED_PROCESSOR_FILES), expected)
        checkpoint = {
            "status": "ready",
            "output_digests": [{"path": name, "sha256": "0" * 64, "bytes": 1} for name in expected[:-1]],
            "output_artifact": {"bundle_manifest_sha256": "0" * 64},
        }
        with tempfile.TemporaryDirectory() as raw:
            with self.assertRaisesRegex(RUNNER.PromotionError, "exact ordered eight-file contract"):
                RUNNER.validate_processor_bundle(checkpoint, pathlib.Path(raw), {}, None)

        checkpoint["output_digests"] = [
            {"path": name, "sha256": "0" * 64, "bytes": 1} for name in expected
        ]
        checkpoint["output_digests"][0], checkpoint["output_digests"][-1] = (
            checkpoint["output_digests"][-1], checkpoint["output_digests"][0],
        )
        with tempfile.TemporaryDirectory() as raw:
            with self.assertRaisesRegex(RUNNER.PromotionError, "exact ordered eight-file contract"):
                RUNNER.validate_processor_bundle(checkpoint, pathlib.Path(raw), {}, None)

    def test_result_only_quarantine_is_verified_as_no_candidate(self) -> None:
        generation = "f" * 64
        processor_run_id = "70000000001-1"
        processor_artifact_run_id = "70000000001"
        result = {
            "status": "quarantined", "reason": "input_expired", "generation_id": generation,
            "source_id": "data_go_kr", "producer_run_id": "36646768289",
            "processor_run_id": processor_run_id, "processor_artifact_run_id": processor_artifact_run_id,
            "processing_replay": False, "candidate_available": False,
        }
        with tempfile.TemporaryDirectory() as raw:
            bundle = pathlib.Path(raw)
            result_path = bundle / "upstream-catalogue-processing-result.json"
            result_path.write_bytes(RUNNER.canonical_json(result))
            digests = [{"path": result_path.name, "sha256": RUNNER.file_sha256(result_path), "bytes": result_path.stat().st_size}]
            locator = {
                "repository": "StatPan/datapan-registry", "run_id": processor_artifact_run_id,
                "name": f"upstream-catalogue-processing-{processor_run_id}", "artifact_id": "123456",
                "expires_at": "2026-10-31T00:00:00Z",
                "bundle_manifest_sha256": hashlib.sha256(RUNNER.canonical_json(digests)).hexdigest(),
            }
            checkpoint = {
                "generation_id": generation, "status": "quarantined", "source_id": "data_go_kr",
                "source_scope": "aggregate_supported_catalog", "output_digests": digests,
                "last_heartbeat_at": "2026-10-01T12:00:00Z",
                "output_artifact": locator, "last_observation": {
                    "producer_run_id": "36646768289", "observed_at": "2026-10-01T12:00:00Z",
                },
                "outcome": {"reason": "input_expired"},
            }
            uploaded_copy = dict(checkpoint)
            uploaded_copy["output_artifact"] = {
                **locator, "artifact_id": None, "expires_at": "2026-10-30T00:00:00Z",
            }
            uploaded_copy.pop("checkpoint_sha256", None)
            uploaded_copy["checkpoint_sha256"] = hashlib.sha256(RUNNER.canonical_json(uploaded_copy)).hexdigest()
            (bundle / "upstream-catalogue-checkpoint-receipt.json").write_text(json.dumps(uploaded_copy), encoding="utf-8")
            diagnostics = [{"api_key": {"provider": "data.go.kr", "id": "legacy"}}]
            with mock.patch.object(
                RUNNER, "validate_processor_link_metadata", return_value=diagnostics,
            ) as validate_diagnostics:
                outcome = RUNNER.validate_processor_bundle(
                    checkpoint, bundle, {}, None, root=SCRIPT.parents[1],
                )
            self.assertEqual(outcome["status"], "quarantined")
            self.assertEqual(outcome["reason"], "input_expired")
            self.assertEqual(outcome["contract_diagnostics"], diagnostics)
            validate_diagnostics.assert_called_once()

            with mock.patch.object(
                RUNNER, "validate_processor_link_metadata",
                side_effect=RUNNER.PromotionError("unsafe resolver diagnostic"),
            ):
                with self.assertRaisesRegex(RUNNER.PromotionError, "unsafe resolver diagnostic"):
                    RUNNER.validate_processor_bundle(
                        checkpoint, bundle, {}, None, root=SCRIPT.parents[1],
                    )

    def test_quarantine_bundle_still_validates_enrichment_schema(self) -> None:
        generation = "f" * 64
        processor_run_id = "70000000001-1"
        processor_artifact_run_id = "70000000001"
        with tempfile.TemporaryDirectory() as raw:
            bundle = pathlib.Path(raw)
            result = {
                "status": "quarantined", "reason": "input_expired", "generation_id": generation,
                "source_id": "data_go_kr", "producer_run_id": "36646768289",
                "processor_run_id": processor_run_id, "processor_artifact_run_id": processor_artifact_run_id,
                "processing_replay": False, "candidate_available": False,
            }
            result_path = bundle / "upstream-catalogue-processing-result.json"
            result_path.write_bytes(RUNNER.canonical_json(result))
            # The bundle is terminal and noncandidate, but the evidence file is
            # still part of its authenticated output contract. A retry/quarantine
            # fast path must not bypass ordinary enrichment schema validation.
            evidence_path = bundle / "upstream-catalogue-enrichment-evidence.json"
            evidence_path.write_bytes(RUNNER.canonical_json({
                "schema_version": "datapan.catalogue-enrichment-evidence.v1",
                "original_candidate_sha256": "e" * 64,
                "provider_index_sha256": "f" * 64,
                "adapter_revision": "f" * 64,
                "extractor_revision": "a" * 64,
                "records": "tampered-not-an-array",
                "worker_outcomes": [],
            }))
            digests = [
                {"path": evidence_path.name, "sha256": RUNNER.file_sha256(evidence_path), "bytes": evidence_path.stat().st_size},
                {"path": result_path.name, "sha256": RUNNER.file_sha256(result_path), "bytes": result_path.stat().st_size},
            ]
            locator = {
                "repository": "StatPan/datapan-registry", "run_id": processor_artifact_run_id,
                "name": f"upstream-catalogue-processing-{processor_run_id}", "artifact_id": "123456",
                "expires_at": "2026-10-31T00:00:00Z",
                "bundle_manifest_sha256": hashlib.sha256(RUNNER.canonical_json(digests)).hexdigest(),
            }
            checkpoint = {
                "generation_id": generation, "status": "quarantined", "source_id": "data_go_kr",
                "source_scope": "aggregate_supported_catalog", "output_digests": digests,
                "last_heartbeat_at": "2026-10-01T12:00:00Z", "detail_records": [],
                "output_artifact": locator,
                "last_observation": {"producer_run_id": "36646768289", "observed_at": "2026-10-01T12:00:00Z"},
                "outcome": {"reason": "input_expired"},
            }
            uploaded_copy = copy.deepcopy(checkpoint)
            uploaded_copy["output_artifact"] = {
                **locator, "artifact_id": None, "expires_at": "2026-10-30T00:00:00Z",
            }
            uploaded_copy.pop("checkpoint_sha256", None)
            uploaded_copy["checkpoint_sha256"] = hashlib.sha256(RUNNER.canonical_json(uploaded_copy)).hexdigest()
            (bundle / "upstream-catalogue-checkpoint-receipt.json").write_bytes(
                RUNNER.canonical_json(uploaded_copy),
            )
            checkpoint["checkpoint_sha256"] = hashlib.sha256(RUNNER.canonical_json(checkpoint)).hexdigest()
            with self.assertRaisesRegex(RUNNER.PromotionError, "does not match the trusted schema"):
                RUNNER.validate_processor_bundle(
                    checkpoint, bundle, {}, None, root=SCRIPT.parents[1],
                )

    def test_c_bundle_validator_binds_resolver_metadata_to_quarantine_and_registered_host(self) -> None:
        page_time = "2026-10-01T10:00:00Z"
        resolved_url = "http://data.seoul.go.kr/dataList/datasetView.do?infId=OA-109"
        metadata = {
            "method": "data_go_kr_select_api_link_url_v1",
            "dataset_id": "2",
            "public_data_pk": "2",
            "public_data_detail_pk": "uddi:fixture-2",
            "page": {
                "url": "https://www.data.go.kr/data/2/openapi.do",
                "effective_url": "https://www.data.go.kr/data/2/openapi.do",
                "sha256": "a" * 64, "bytes": 100, "observed_at": page_time,
            },
            "resolver": {
                "request_url": "https://www.data.go.kr/tcs/dss/selectApiLinkUrl.do?publicDataPk=2",
                "effective_url": "https://www.data.go.kr/tcs/dss/selectApiLinkUrl.do?publicDataPk=2",
                "sha256": "b" * 64, "bytes": 190, "observed_at": page_time,
                "public_data_detail_pk": "uddi:fixture-2",
                "resolved_url": resolved_url,
                "resolved_url_sha256": hashlib.sha256(resolved_url.encode()).hexdigest(),
            },
        }
        source_sha = "c" * 64
        guide_sha = "d" * 64
        diagnostic = {"code": "resolved_link_operation_contract_unproven", "phase": "resolver"}
        outcome = {
            "api_key": {"provider": "data.go.kr", "id": "2"}, "status": "quarantined",
            "source_sha256": source_sha, "guide_sha256": guide_sha,
            "failure_diagnostic": diagnostic, "link_metadata": metadata,
        }
        checkpoint = {"detail_records": [{
            "id": "2", "status": "quarantined", "source_sha256": source_sha,
            "guide_sha256": guide_sha, "failure_diagnostic": diagnostic, "link_metadata": metadata,
        }]}
        evidence = {
            "schema_version": "datapan.catalogue-enrichment-evidence.v1",
            "original_candidate_sha256": "e" * 64,
            "provider_index_sha256": "f" * 64,
            "adapter_revision": "f" * 64,
            "extractor_revision": "a" * 64,
            "records": [], "worker_outcomes": [outcome],
        }
        with tempfile.TemporaryDirectory() as raw:
            bundle = pathlib.Path(raw)
            evidence_path = bundle / "upstream-catalogue-enrichment-evidence.json"
            evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
            legacy_projection = RUNNER.validate_processor_link_metadata(
                checkpoint, bundle, root=SCRIPT.parents[1], validate_seoul=False,
            )
            self.assertEqual(len(legacy_projection), 1)
            self.assertEqual(legacy_projection[0]["detail_status"], "legacy_detail_unknown")
            self.assertEqual(
                legacy_projection[0]["next_action"], "inspect_bound_validation_evidence",
            )

            mappings = {
                "no_reviewed_declaration": (
                    "2", ["reviewed_operation_declaration"], "review_authoritative_declaration",
                ),
                "validation_detail_unknown": (
                    "2", [], "inspect_bound_validation_evidence",
                ),
                "subject_binding_unproven": (
                    "15056854", ["subject_binding"], "verify_subject_binding",
                ),
                "declaration_evidence_rejected": (
                    "15056854", ["declaration_source_binding", "operation_contract_validation"],
                    "review_declaration_evidence",
                ),
            }
            for reason, (identity, requirements, action) in mappings.items():
                with self.subTest(reason=reason):
                    modern = copy.deepcopy(evidence)
                    modern_checkpoint = copy.deepcopy(checkpoint)
                    modern_outcome = modern["worker_outcomes"][0]
                    modern_detail = modern_checkpoint["detail_records"][0]
                    if identity != "2":
                        modern_outcome["api_key"]["id"] = identity
                        modern_detail["id"] = identity
                        for row in (modern_outcome, modern_detail):
                            row["link_metadata"]["dataset_id"] = identity
                            row["link_metadata"]["public_data_pk"] = identity
                            row["link_metadata"]["public_data_detail_pk"] = "uddi:fixture-" + identity
                            row["link_metadata"]["page"]["url"] = f"https://www.data.go.kr/data/{identity}/openapi.do"
                            row["link_metadata"]["page"]["effective_url"] = f"https://www.data.go.kr/data/{identity}/openapi.do"
                            row["link_metadata"]["resolver"]["request_url"] = (
                                "https://www.data.go.kr/tcs/dss/selectApiLinkUrl.do?publicDataPk=" + identity
                            )
                            row["link_metadata"]["resolver"]["effective_url"] = (
                                "https://www.data.go.kr/tcs/dss/selectApiLinkUrl.do?publicDataPk=" + identity
                            )
                            row["link_metadata"]["resolver"]["public_data_detail_pk"] = "uddi:fixture-" + identity
                    contract_failure = {
                        "version": 1,
                        "reason": reason,
                        "unresolved_requirements": requirements,
                        "next_action": action,
                    }
                    modern_outcome["failure_diagnostic"]["contract_failure"] = copy.deepcopy(contract_failure)
                    modern_detail["failure_diagnostic"]["contract_failure"] = copy.deepcopy(contract_failure)
                    evidence_path.write_text(json.dumps(modern), encoding="utf-8")
                    projected = RUNNER.validate_processor_link_metadata(
                        modern_checkpoint, bundle, root=SCRIPT.parents[1], validate_seoul=False,
                    )
                    self.assertEqual(projected[0]["contract_failure"], contract_failure)
                    self.assertEqual(projected[0]["next_action"], action)
                    self.assertRegex(projected[0]["worker_outcome_sha256"], r"^[a-f0-9]{64}$")

            forged_subject = copy.deepcopy(evidence)
            forged_checkpoint = copy.deepcopy(checkpoint)
            forged_failure = {
                "version": 1,
                "reason": "subject_binding_unproven",
                "unresolved_requirements": ["subject_binding"],
                "next_action": "verify_subject_binding",
            }
            forged_subject["worker_outcomes"][0]["failure_diagnostic"]["contract_failure"] = forged_failure
            forged_checkpoint["detail_records"][0]["failure_diagnostic"]["contract_failure"] = forged_failure
            evidence_path.write_text(json.dumps(forged_subject), encoding="utf-8")
            with self.assertRaisesRegex(RUNNER.PromotionError, "contract diagnostic is invalid"):
                RUNNER.validate_processor_link_metadata(
                    forged_checkpoint, bundle, root=SCRIPT.parents[1], validate_seoul=False,
                )

            invalid = copy.deepcopy(evidence)
            bad_metadata = invalid["worker_outcomes"][0]["link_metadata"]
            bad_metadata["resolver"]["resolved_url"] = "http://unregistered.example.test/guide"
            bad_metadata["resolver"]["resolved_url_sha256"] = hashlib.sha256(
                bad_metadata["resolver"]["resolved_url"].encode(),
            ).hexdigest()
            checkpoint["detail_records"][0]["link_metadata"] = bad_metadata
            evidence_path.write_text(json.dumps(invalid), encoding="utf-8")
            with self.assertRaisesRegex(RUNNER.PromotionError, "link metadata provenance is invalid"):
                RUNNER.validate_processor_link_metadata(checkpoint, bundle, root=SCRIPT.parents[1])

            secret_evidence = copy.deepcopy(evidence)
            secret_metadata = secret_evidence["worker_outcomes"][0]["link_metadata"]
            secret_url = "http://data.seoul.go.kr/dataList?refresh%5Ftoken=SYNTHETIC_TEST_VALUE"
            secret_metadata["resolver"]["resolved_url"] = secret_url
            secret_metadata["resolver"]["resolved_url_sha256"] = hashlib.sha256(
                secret_url.encode("utf-8"),
            ).hexdigest()
            checkpoint["detail_records"][0]["link_metadata"] = copy.deepcopy(secret_metadata)
            evidence_path.write_text(json.dumps(secret_evidence), encoding="utf-8")
            with self.assertRaisesRegex(RUNNER.PromotionError, "link metadata provenance is invalid"):
                RUNNER.validate_processor_link_metadata(checkpoint, bundle, root=SCRIPT.parents[1])

            stripped = copy.deepcopy(evidence)
            stripped["worker_outcomes"][0].pop("link_metadata")
            stripped_checkpoint = copy.deepcopy(checkpoint)
            stripped_checkpoint["detail_records"][0].pop("link_metadata")
            evidence_path.write_text(json.dumps(stripped), encoding="utf-8")
            with self.assertRaisesRegex(RUNNER.PromotionError, "does not match the trusted schema"):
                RUNNER.validate_processor_link_metadata(stripped_checkpoint, bundle, root=SCRIPT.parents[1])

            evidence_path.unlink()
            with self.assertRaisesRegex(RUNNER.PromotionError, "missing its enrichment evidence"):
                RUNNER.validate_processor_link_metadata(checkpoint, bundle, root=SCRIPT.parents[1])

    def test_c_authenticates_complete_composer_diagnostic_projection(self) -> None:
        modern_failure = {
            "version": 1,
            "reason": "no_reviewed_declaration",
            "unresolved_requirements": ["reviewed_operation_declaration"],
            "next_action": "review_authoritative_declaration",
        }
        admitted = [{
            "api_key": {"provider": "data.go.kr", "id": "2"},
            "worker_status": "quarantined",
            "source_sha256": "a" * 64,
            "guide_sha256": "b" * 64,
            "worker_outcome_sha256": "c" * 64,
            "detail_status": "verified",
            "next_action": "review_authoritative_declaration",
            "contract_failure": modern_failure,
        }, {
            "api_key": {"provider": "data.go.kr", "id": "3"},
            "worker_status": "retry",
            "source_sha256": "d" * 64,
            "guide_sha256": "e" * 64,
            "worker_outcome_sha256": "f" * 64,
            "detail_status": "legacy_detail_unknown",
            "next_action": "inspect_bound_validation_evidence",
        }]
        modern_projection = {
            "worker_outcome_sha256": "c" * 64,
            "contract_failure": modern_failure,
            "next_action": "review_authoritative_declaration",
        }
        legacy_projection = {
            "worker_outcome_sha256": "f" * 64,
            "contract_failure_status": "legacy_detail_unknown",
            "next_action": "inspect_bound_validation_evidence",
        }
        outputs = {
            "semantic-diff.json": {"api_decisions": [{
                "api_key": {"provider": "data.go.kr", "id": "2"},
                "disposition": "quarantine", "worker_outcome_status": "quarantined",
                "worker_source_sha256": "a" * 64, "worker_guide_sha256": "b" * 64,
                **modern_projection,
            }, {
                "api_key": {"provider": "data.go.kr", "id": "3"},
                "disposition": "retain_worker_pending", "worker_outcome_status": "retry",
                "worker_source_sha256": "d" * 64, "worker_guide_sha256": "e" * 64,
                **legacy_projection,
            }]},
            "regeneration-queue.json": {"items": [{
                "api_key": {"provider": "data.go.kr", "id": "2"},
                "reason_codes": ["worker_detail_quarantined"],
                "required_evidence": ["reviewed_operation_declaration"],
                **modern_projection,
            }, {
                "api_key": {"provider": "data.go.kr", "id": "3"},
                "reason_codes": ["worker_detail_retry"], "required_evidence": [],
                **legacy_projection,
            }]},
            "quarantine.json": {"items": [{
                "api_key": {"provider": "data.go.kr", "id": "2"},
                "reason_codes": ["worker_detail_quarantined"],
                "record_state": "baseline_retained", **modern_projection,
            }]},
        }

        def write_outputs(directory: pathlib.Path, values: dict[str, dict]) -> None:
            for name, value in values.items():
                (directory / name).write_bytes(RUNNER.canonical_json(value))

        with tempfile.TemporaryDirectory() as raw:
            bundle = pathlib.Path(raw)
            write_outputs(bundle, outputs)
            RUNNER.validate_processor_contract_diagnostic_outputs(bundle, admitted)

            def drop_projection(values: dict[str, dict]) -> None:
                values["semantic-diff.json"]["api_decisions"][0].pop("contract_failure")

            def copy_other_digest(values: dict[str, dict]) -> None:
                values["regeneration-queue.json"]["items"][0]["worker_outcome_sha256"] = "f" * 64

            def swap_subject(values: dict[str, dict]) -> None:
                rows = values["regeneration-queue.json"]["items"]
                rows[0]["api_key"], rows[1]["api_key"] = rows[1]["api_key"], rows[0]["api_key"]

            def duplicate_subject(values: dict[str, dict]) -> None:
                values["semantic-diff.json"]["api_decisions"].append(
                    copy.deepcopy(values["semantic-diff.json"]["api_decisions"][0]),
                )

            def inject_unrelated(values: dict[str, dict]) -> None:
                row = copy.deepcopy(values["regeneration-queue.json"]["items"][0])
                row["api_key"]["id"] = "unrelated"
                values["regeneration-queue.json"]["items"].append(row)

            def change_required_evidence(values: dict[str, dict]) -> None:
                values["regeneration-queue.json"]["items"][0]["required_evidence"] = []

            def remove_quarantine(values: dict[str, dict]) -> None:
                values["quarantine.json"]["items"] = []

            for label, mutate in {
                "dropped_detail": drop_projection,
                "copied_digest": copy_other_digest,
                "swapped_subject": swap_subject,
                "duplicate_subject": duplicate_subject,
                "unrelated_projection": inject_unrelated,
                "wrong_required_evidence": change_required_evidence,
                "missing_quarantine": remove_quarantine,
            }.items():
                with self.subTest(case=label):
                    tampered = copy.deepcopy(outputs)
                    mutate(tampered)
                    write_outputs(bundle, tampered)
                    with self.assertRaises(RUNNER.PromotionError):
                        RUNNER.validate_processor_contract_diagnostic_outputs(bundle, admitted)

    def test_c_authenticates_historical_encoding_only_from_exact_composer_identity(self) -> None:
        fixture = json.loads((
            pathlib.Path(__file__).parent
            / "fixtures/upstream_catalogue/legacy-link-contract-composer-9fa015c.json"
        ).read_text(encoding="utf-8"))
        receipt = json.loads(base64.b64decode(
            fixture["payloads"]["composition-receipt.json"]["base64"], validate=True,
        ))
        outcome = fixture["enrichment_evidence"]["worker_outcomes"][0]
        admitted = [{
            "api_key": copy.deepcopy(outcome["api_key"]),
            "worker_status": outcome["status"],
            "source_sha256": outcome["source_sha256"],
            "guide_sha256": outcome["guide_sha256"],
            "worker_outcome_sha256": hashlib.sha256(RUNNER.canonical_json(outcome)).hexdigest(),
            "detail_status": "legacy_detail_unknown",
            "next_action": "inspect_bound_validation_evidence",
        }]
        self.assertEqual(
            RUNNER.authenticate_contract_diagnostic_encoding(
                receipt, RUNNER.HISTORICAL_LINK_CONTRACT_COMPOSER,
            ),
            "historical",
        )
        self.assertEqual(
            RUNNER.authenticate_contract_diagnostic_encoding(receipt, None),
            "projected",
        )
        with self.assertRaisesRegex(RUNNER.PromotionError, "differs from its authenticated producer"):
            RUNNER.authenticate_contract_diagnostic_encoding(
                receipt, {"bytes": 1, "sha256": "a" * 64},
            )

        with tempfile.TemporaryDirectory() as raw:
            bundle = pathlib.Path(raw)
            original_bytes: dict[str, bytes] = {}
            for name in ("semantic-diff.json", "regeneration-queue.json", "quarantine.json"):
                payload = base64.b64decode(fixture["payloads"][name]["base64"], validate=True)
                original_bytes[name] = payload
                (bundle / name).write_bytes(payload)
            RUNNER.validate_processor_contract_diagnostic_outputs(
                bundle, admitted, encoding="historical",
            )
            self.assertEqual(
                {name: (bundle / name).read_bytes() for name in original_bytes},
                original_bytes,
            )

            modern = copy.deepcopy(admitted)
            modern[0].update({
                "detail_status": "verified",
                "contract_failure": {
                    "version": 1,
                    "reason": "no_reviewed_declaration",
                    "unresolved_requirements": ["reviewed_operation_declaration"],
                    "next_action": "review_authoritative_declaration",
                },
                "next_action": "review_authoritative_declaration",
            })
            with self.assertRaisesRegex(RUNNER.PromotionError, "cannot carry a modern"):
                RUNNER.validate_processor_contract_diagnostic_outputs(
                    bundle, modern, encoding="historical",
                )

            for label, mutate in {
                "wrong_requirements": lambda value: value["regeneration-queue.json"]["items"][0].update(
                    required_evidence=[],
                ),
                "mixed_projection": lambda value: value["semantic-diff.json"]["api_decisions"][0].update(
                    contract_failure_status="legacy_detail_unknown",
                ),
                "duplicate": lambda value: value["semantic-diff.json"]["api_decisions"].append(
                    copy.deepcopy(value["semantic-diff.json"]["api_decisions"][0]),
                ),
            }.items():
                with self.subTest(case=label):
                    values = {name: json.loads(payload) for name, payload in original_bytes.items()}
                    mutate(values)
                    for name, value in values.items():
                        (bundle / name).write_bytes(RUNNER.canonical_json(value))
                    with self.assertRaises(RUNNER.PromotionError):
                        RUNNER.validate_processor_contract_diagnostic_outputs(
                            bundle, admitted, encoding="historical",
                        )

    def test_composer_identity_uses_exact_authenticated_git_blob_and_unavailable_is_modern(self) -> None:
        root = pathlib.Path(__file__).parents[1]
        head = subprocess.run(
            ("git", "rev-parse", "HEAD"), cwd=root, check=True, text=True, capture_output=True,
        ).stdout.strip()
        expected_bytes = (root / RUNNER.PROCESSOR_COMPOSITION_INPUTS["composer"]).read_bytes()
        real_popen = subprocess.Popen
        with mock.patch.object(RUNNER.subprocess, "Popen", wraps=real_popen) as spawn:
            self.assertEqual(
                RUNNER.processor_composer_source_identity(root, head),
                {"bytes": len(expected_bytes), "sha256": hashlib.sha256(expected_bytes).hexdigest()},
            )
        environment = spawn.call_args.kwargs["env"]
        self.assertEqual(environment["GIT_NO_LAZY_FETCH"], "1")
        self.assertEqual(environment["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(environment["GIT_PAGER"], "cat")
        self.assertEqual(
            RUNNER.processor_composer_source_identity(
                root, "9fa015c2b3075ff50c003c14f682ae9560c3247d",
            ),
            RUNNER.HISTORICAL_LINK_CONTRACT_COMPOSER,
        )
        self.assertIsNone(RUNNER.processor_composer_source_identity(root, "f" * 40))
        with mock.patch.object(RUNNER.subprocess, "Popen") as spawn:
            self.assertIsNone(RUNNER.processor_composer_source_identity(root, "not-a-sha"))
            spawn.assert_not_called()

    def test_composer_identity_rejects_a_real_local_blob_over_the_stdout_cap(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            subprocess.run(("git", "init", "-q"), cwd=root, check=True)
            subprocess.run(("git", "config", "user.email", "test@example.invalid"), cwd=root, check=True)
            subprocess.run(("git", "config", "user.name", "Test"), cwd=root, check=True)
            composer = root / RUNNER.PROCESSOR_COMPOSITION_INPUTS["composer"]
            composer.parent.mkdir(parents=True)
            composer.write_bytes(b"x" * (RUNNER.MAX_PROCESSOR_COMPOSER_BYTES + 1))
            subprocess.run(("git", "add", composer.relative_to(root).as_posix()), cwd=root, check=True)
            subprocess.run(("git", "commit", "-qm", "oversized composer"), cwd=root, check=True)
            head = subprocess.run(
                ("git", "rev-parse", "HEAD"), cwd=root, check=True, text=True, capture_output=True,
            ).stdout.strip()
            self.assertIsNone(RUNNER.processor_composer_source_identity(root, head))

    def test_composer_identity_never_lazy_fetches_a_missing_promisor_blob(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            source = root / "source"
            partial = root / "partial"
            source.mkdir()
            subprocess.run(("git", "init", "-q"), cwd=source, check=True)
            subprocess.run(("git", "config", "user.email", "test@example.invalid"), cwd=source, check=True)
            subprocess.run(("git", "config", "user.name", "Test"), cwd=source, check=True)
            subprocess.run(("git", "config", "uploadpack.allowFilter", "true"), cwd=source, check=True)
            composer = source / RUNNER.PROCESSOR_COMPOSITION_INPUTS["composer"]
            composer.parent.mkdir(parents=True)
            composer.write_text("promisor composer fixture\n", encoding="utf-8")
            subprocess.run(("git", "add", "."), cwd=source, check=True)
            subprocess.run(("git", "commit", "-qm", "promisor source"), cwd=source, check=True)
            subprocess.run(
                (
                    "git", "-c", "protocol.file.allow=always", "clone", "--filter=blob:none",
                    "--no-checkout", source.resolve().as_uri(), str(partial),
                ),
                check=True,
                capture_output=True,
            )
            self.assertEqual(
                subprocess.run(
                    ("git", "config", "--get", "remote.origin.promisor"),
                    cwd=partial, check=True, text=True, capture_output=True,
                ).stdout.strip(),
                "true",
            )
            self.assertEqual(
                subprocess.run(
                    ("git", "config", "--get", "remote.origin.partialclonefilter"),
                    cwd=partial, check=True, text=True, capture_output=True,
                ).stdout.strip(),
                "blob:none",
            )
            head = subprocess.run(
                ("git", "rev-parse", "HEAD"), cwd=partial, check=True, text=True, capture_output=True,
            ).stdout.strip()
            blob = subprocess.run(
                ("git", "rev-parse", f"{head}:{RUNNER.PROCESSOR_COMPOSITION_INPUTS['composer']}"),
                cwd=partial, check=True, text=True, capture_output=True,
            ).stdout.strip()

            fake_bin = root / "bin"
            fake_bin.mkdir()
            fetch_marker = root / "promisor-fetch-invoked"
            remote_helper = fake_bin / "git-remote-trapfetch"
            remote_helper.write_text(
                f"#!{sys.executable}\n"
                "import os, pathlib, sys\n"
                "pathlib.Path(os.environ['PROMISOR_FETCH_MARKER']).write_text('invoked\\n')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            remote_helper.chmod(0o755)
            subprocess.run(
                ("git", "remote", "set-url", "origin", "trapfetch::missing"),
                cwd=partial, check=True,
            )
            environment = {
                "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                "PROMISOR_FETCH_MARKER": str(fetch_marker),
            }
            with mock.patch.dict(RUNNER.os.environ, environment, clear=False):
                self.assertIsNone(RUNNER.processor_composer_source_identity(partial, head))
            self.assertFalse(fetch_marker.exists())

            missing = subprocess.run(
                ("git", "cat-file", "-e", blob),
                cwd=partial,
                env={
                    **os.environ,
                    "GIT_NO_LAZY_FETCH": "1",
                    "GIT_TERMINAL_PROMPT": "0",
                    "PATH": environment["PATH"],
                    "PROMISOR_FETCH_MARKER": str(fetch_marker),
                },
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(missing.returncode, 0)
            self.assertFalse(fetch_marker.exists())

    def test_composer_identity_bounds_stderr_and_timeout_then_reaps_and_closes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_git = fake_bin / "git"
            fake_git.write_text(
                f"#!{sys.executable}\n"
                "import json, os, pathlib, signal, sys, time\n"
                "pathlib.Path(os.environ['FAKE_GIT_PID']).write_text(str(os.getpid()))\n"
                "pathlib.Path(os.environ['FAKE_GIT_ENV']).write_text(json.dumps({\n"
                "    'GIT_NO_LAZY_FETCH': os.environ.get('GIT_NO_LAZY_FETCH'),\n"
                "    'GIT_TERMINAL_PROMPT': os.environ.get('GIT_TERMINAL_PROMPT'),\n"
                "    'GIT_PAGER': os.environ.get('GIT_PAGER'),\n"
                "}, sort_keys=True))\n"
                "def term(_signum, _frame):\n"
                "    pathlib.Path(os.environ['FAKE_GIT_TERM']).write_text('terminate\\n')\n"
                "signal.signal(signal.SIGTERM, term)\n"
                "if os.environ['FAKE_GIT_MODE'] == 'stderr':\n"
                f"    sys.stderr.buffer.write(b'x' * {RUNNER.MAX_PROCESSOR_COMPOSER_STDERR_BYTES + 4096})\n"
                "    sys.stderr.buffer.flush()\n"
                "while True:\n"
                "    time.sleep(1)\n",
                encoding="utf-8",
            )
            fake_git.chmod(0o755)
            real_popen = subprocess.Popen

            for mode, timeout in (("stderr", 2.0), ("timeout", 0.2)):
                with self.subTest(mode=mode):
                    pid_path = root / f"{mode}.pid"
                    env_path = root / f"{mode}.env"
                    term_path = root / f"{mode}.term"
                    processes = []
                    cleanup_events = []

                    def spawn(*args, **kwargs):
                        process = real_popen(*args, **kwargs)
                        processes.append(process)
                        _track_processor_composer_cleanup(process, cleanup_events)
                        return process

                    environment = {
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                        "FAKE_GIT_MODE": mode,
                        "FAKE_GIT_PID": str(pid_path),
                        "FAKE_GIT_ENV": str(env_path),
                        "FAKE_GIT_TERM": str(term_path),
                    }
                    started = time.monotonic()
                    with (
                        mock.patch.dict(RUNNER.os.environ, environment, clear=False),
                        mock.patch.object(
                            RUNNER, "PROCESSOR_COMPOSER_READ_TIMEOUT_SECONDS", timeout,
                        ),
                        mock.patch.object(
                            RUNNER, "PROCESSOR_COMPOSER_TERMINATE_GRACE_SECONDS", 0.05,
                        ),
                        mock.patch.object(RUNNER.subprocess, "Popen", side_effect=spawn),
                    ):
                        self.assertIsNone(
                            RUNNER.processor_composer_source_identity(root, "a" * 40),
                        )
                    self.assertLess(time.monotonic() - started, 1.5)
                    self.assertEqual(len(processes), 1)
                    process = processes[0]
                    self.assertIsNotNone(process.returncode)
                    self.assertTrue(process.stdout.closed)
                    self.assertTrue(process.stderr.closed)
                    self.assertEqual(
                        cleanup_events,
                        ["terminate", "wait", "wait-timeout", "kill", "wait"],
                    )
                    identity_environment = json.loads(env_path.read_text(encoding="utf-8"))
                    self.assertEqual(identity_environment, {
                        "GIT_NO_LAZY_FETCH": "1",
                        "GIT_PAGER": "cat",
                        "GIT_TERMINAL_PROMPT": "0",
                    })
                    pid = int(pid_path.read_text(encoding="utf-8"))
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                    with self.assertRaises(ChildProcessError):
                        os.waitpid(pid, os.WNOHANG)

    def test_composer_identity_owns_every_post_spawn_fault_and_cancellation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_git = fake_bin / "git"
            fake_git.write_text(
                f"#!{sys.executable}\n"
                "import os, pathlib, signal, time\n"
                "pathlib.Path(os.environ['FAKE_GIT_PID']).write_text(str(os.getpid()))\n"
                "def term(_signum, _frame):\n"
                "    if os.environ['FAKE_GIT_LABEL'] == 'stdout-close':\n"
                "        while True:\n"
                "            time.sleep(1)\n"
                "    pathlib.Path(os.environ['FAKE_GIT_TERM']).write_text('terminate\\n')\n"
                "signal.signal(signal.SIGTERM, term)\n"
                "pathlib.Path(os.environ['FAKE_GIT_READY']).write_text('ready\\n')\n"
                "while True:\n"
                "    time.sleep(1)\n",
                encoding="utf-8",
            )
            fake_git.chmod(0o755)
            real_popen = subprocess.Popen
            real_cleanup = RUNNER._terminate_and_reap_processor_composer_read

            class FaultingStdout:
                def __init__(self, stream) -> None:
                    self.stream = stream

                def fileno(self) -> int:
                    return self.stream.fileno()

                @property
                def closed(self) -> bool:
                    return self.stream.closed

                def close(self) -> None:
                    self.stream.close()
                    raise RuntimeError("stdout close fault")

            def exercise(
                label: str,
                selector_factory,
                *,
                expected_exception: type[BaseException] | None = None,
                cleanup_fault: bool = False,
                stdout_close_fault: bool = False,
            ) -> object | None:
                pid_path = root / f"{label}.pid"
                ready_path = root / f"{label}.ready"
                term_path = root / f"{label}.term"
                processes = []
                original_streams = []
                cleanup_events = []

                def wait_until_ready() -> None:
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        if ready_path.is_file():
                            return
                        if processes and processes[0].poll() is not None:
                            break
                        time.sleep(0.005)
                    raise AssertionError(f"{label} child did not become ready")

                def spawn(*args, **kwargs):
                    process = real_popen(*args, **kwargs)
                    processes.append(process)
                    original_streams.append((process.stdout, process.stderr))
                    _track_processor_composer_cleanup(process, cleanup_events)
                    if stdout_close_fault:
                        process.stdout = FaultingStdout(process.stdout)
                    return process

                def faulting_cleanup(process) -> None:
                    real_cleanup(process)
                    raise RuntimeError("process cleanup fault")

                environment = {
                    "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                    "FAKE_GIT_PID": str(pid_path),
                    "FAKE_GIT_READY": str(ready_path),
                    "FAKE_GIT_TERM": str(term_path),
                    "FAKE_GIT_LABEL": label,
                }
                selector = selector_factory(wait_until_ready)
                try:
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(mock.patch.dict(RUNNER.os.environ, environment, clear=False))
                        stack.enter_context(mock.patch.object(
                            RUNNER, "PROCESSOR_COMPOSER_TERMINATE_GRACE_SECONDS", 0.05,
                        ))
                        stack.enter_context(mock.patch.object(
                            RUNNER.subprocess, "Popen", side_effect=spawn,
                        ))
                        stack.enter_context(mock.patch.object(
                            RUNNER.selectors, "DefaultSelector", side_effect=selector,
                        ))
                        if cleanup_fault:
                            stack.enter_context(mock.patch.object(
                                RUNNER,
                                "_terminate_and_reap_processor_composer_read",
                                side_effect=faulting_cleanup,
                            ))
                        if expected_exception is None:
                            result = RUNNER.processor_composer_source_identity(root, "a" * 40)
                        else:
                            with self.assertRaises(expected_exception):
                                RUNNER.processor_composer_source_identity(root, "a" * 40)
                            result = None

                    self.assertEqual(len(processes), 1)
                    process = processes[0]
                    stdout, stderr = original_streams[0]
                    self.assertIsNotNone(process.returncode)
                    self.assertTrue(stdout.closed)
                    self.assertTrue(stderr.closed)
                    self.assertEqual(
                        cleanup_events,
                        ["terminate", "wait", "wait-timeout", "kill", "wait"],
                    )
                    if label == "stdout-close":
                        self.assertFalse(term_path.exists())
                    pid = int(pid_path.read_text(encoding="utf-8"))
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                    with self.assertRaises(ChildProcessError):
                        os.waitpid(pid, os.WNOHANG)
                    return result
                finally:
                    for process in processes:
                        if process.poll() is None:
                            process.kill()
                            process.wait()
                        for stream in (process.stdout, process.stderr):
                            if stream is not None and not stream.closed:
                                try:
                                    stream.close()
                                except RuntimeError:
                                    pass

            class RegistrationFaultSelector:
                def __init__(self, wait_until_ready) -> None:
                    self.wait_until_ready = wait_until_ready
                    self.registered = 0
                    self.closed = False

                def register(self, _stream, _events) -> None:
                    self.registered += 1
                    if self.registered == 2:
                        self.wait_until_ready()
                        raise OSError(errno.EMFILE, "selector register fault")

                def close(self) -> None:
                    self.closed = True

            class SelectFaultSelector:
                def __init__(
                    self, wait_until_ready, fault: BaseException, *, close_fault: bool = False,
                ) -> None:
                    self.wait_until_ready = wait_until_ready
                    self.fault = fault
                    self.close_fault = close_fault
                    self.closed = False

                def register(self, _stream, _events) -> None:
                    pass

                def get_map(self) -> dict[str, bool]:
                    return {"owned": True}

                def select(self, _timeout):
                    self.wait_until_ready()
                    raise self.fault

                def close(self) -> None:
                    self.closed = True
                    if self.close_fault:
                        raise RuntimeError("selector close fault")

            def constructor_fault(wait_until_ready):
                def construct():
                    wait_until_ready()
                    raise OSError(errno.EMFILE, "selector constructor fault")

                return construct

            self.assertIsNone(exercise("constructor", constructor_fault))

            registration_instances = []

            def registration_fault(wait_until_ready):
                selector = RegistrationFaultSelector(wait_until_ready)
                registration_instances.append(selector)
                return lambda: selector

            self.assertIsNone(exercise("registration", registration_fault))
            self.assertTrue(registration_instances[0].closed)

            cancellation_instances = []

            def cancellation(wait_until_ready):
                selector = SelectFaultSelector(wait_until_ready, KeyboardInterrupt())
                cancellation_instances.append(selector)
                return lambda: selector

            exercise("cancellation", cancellation, expected_exception=KeyboardInterrupt)
            self.assertTrue(cancellation_instances[0].closed)

            cleanup_instances = []

            def cleanup_error(wait_until_ready):
                selector = SelectFaultSelector(
                    wait_until_ready, OSError(errno.EIO, "selector read fault"),
                )
                cleanup_instances.append(selector)
                return lambda: selector

            exercise(
                "process-cleanup", cleanup_error,
                expected_exception=RuntimeError, cleanup_fault=True,
            )
            self.assertTrue(cleanup_instances[0].closed)

            selector_close_instances = []

            def selector_close_error(wait_until_ready):
                selector = SelectFaultSelector(
                    wait_until_ready,
                    OSError(errno.EIO, "selector read fault"),
                    close_fault=True,
                )
                selector_close_instances.append(selector)
                return lambda: selector

            exercise("selector-close", selector_close_error, expected_exception=RuntimeError)
            self.assertTrue(selector_close_instances[0].closed)

            stdout_close_instances = []

            def stdout_close_error(wait_until_ready):
                selector = SelectFaultSelector(
                    wait_until_ready, OSError(errno.EIO, "selector read fault"),
                )
                stdout_close_instances.append(selector)
                return lambda: selector

            exercise(
                "stdout-close", stdout_close_error,
                expected_exception=RuntimeError, stdout_close_fault=True,
            )
            self.assertTrue(stdout_close_instances[0].closed)


class DurableProcessorRecoveryTests(unittest.TestCase):
    repository = "StatPan/datapan-registry"
    default_branch = "main"
    source_sha = "a" * 40
    expiry = "2026-10-31T00:00:00Z"

    def generation_inputs(
        self,
        candidate_sha256: str = "d" * 64,
        baseline_sha256: str = "c" * 64,
    ) -> dict[str, object]:
        return {
            "source_id": "data_go_kr",
            "source_scope": "aggregate_supported_catalog",
            "baseline_sha256": baseline_sha256,
            "candidate_sha256": candidate_sha256,
            "observation_failure_sha256": None,
            "policy_sha256": "e" * 64,
            "adapter_revision": "1" * 64,
            "generator_revision": "2" * 64,
            "extractor_revision": "3" * 64,
        }

    @staticmethod
    def seal(checkpoint: dict) -> dict:
        checkpoint.pop("checkpoint_sha256", None)
        checkpoint["checkpoint_sha256"] = hashlib.sha256(RUNNER.canonical_json(checkpoint)).hexdigest()
        return checkpoint

    def schema(self, root: pathlib.Path) -> pathlib.Path:
        path = root / "checkpoint.schema.json"
        fixture = pathlib.Path(__file__).parent / "fixtures/schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json"
        production = pathlib.Path(__file__).parents[1] / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json"
        source = production if production.is_file() else fixture
        if production.is_file():
            self.assertEqual(production.read_bytes(), fixture.read_bytes(), "test fixture must match the producer checkpoint schema")
        path.write_bytes(source.read_bytes())
        return path

    def checkpoint(
        self, *, run_id: str = "70000000001", attempt: str = "2",
        candidate_sha256: str = "d" * 64, observed_at: str = "2026-10-02T17:00:00Z",
        baseline_sha256: str = "c" * 64,
        **locator_updates: object,
    ) -> dict:
        generation_inputs = self.generation_inputs(candidate_sha256, baseline_sha256)
        generation = hashlib.sha256(RUNNER.canonical_json(generation_inputs)).hexdigest()
        locator = {
            "repository": self.repository,
            "run_id": run_id,
            "name": f"upstream-catalogue-processing-{run_id}-{attempt}",
            "artifact_id": "123456",
            "expires_at": self.expiry,
            "bundle_manifest_sha256": "b" * 64,
        }
        locator.update(locator_updates)
        value = {
            "schema_version": RUNNER.PROCESSOR_SCHEMA,
            "source_id": "data_go_kr",
            "source_scope": "aggregate_supported_catalog",
            "generation_id": generation,
            "generation_inputs": generation_inputs,
            "observed_at": observed_at,
            "last_observation": {
                "observed_at": observed_at,
                "producer_run_id": "36646768289",
                "refresh_evidence_sha256": "f" * 64,
                "collection_status": "success",
                "execution_mode": "fixture",
            },
            "observation_count": 1,
            "last_heartbeat_at": observed_at,
            "last_progress_at": observed_at,
            "status": "ready",
            "attempts_consumed": 0,
            "attempts_by_id": {},
            "detail_retry_reset_ids": [],
            "request_reservation": None,
            "detail_records": [],
            "detail_queue_cursor": 0,
            "lease": None,
            "fencing_token": 1,
            "outcome": {"reason": "ready"},
            "output_artifact": locator,
            "output_digests": [],
            "input_artifacts": [{
                "run_id": "36646768289",
                "name": "upstream-catalogue-refresh-36646768289",
                "artifact_id": "987654",
                "expires_at": self.expiry,
                "candidate_sha256": candidate_sha256,
                "evidence_sha256": "b" * 64,
                "diff_sha256": "c" * 64,
            }],
        }
        return self.seal(value)

    def ready_bundle(
        self,
        root: pathlib.Path,
        *,
        input_digests: dict[str, object] | None = None,
    ) -> tuple[pathlib.Path, dict, dict]:
        bundle = root / "bundle"
        bundle.mkdir()
        candidate_bytes = b'{"candidate":true}\n'
        candidate_sha = hashlib.sha256(candidate_bytes).hexdigest()
        checkpoint = self.checkpoint(candidate_sha256=candidate_sha)
        baseline_sha = checkpoint["generation_inputs"]["baseline_sha256"]
        composition_inputs = input_digests or {
            "baseline": {"bytes": 24, "sha256": baseline_sha},
            "candidate": {"bytes": len(candidate_bytes), "sha256": candidate_sha},
        }
        composition = {
            "schema_version": "datapan.catalogue-composition-receipt.v1",
            "input_digests": composition_inputs,
            "status": "ready_scoped",
        }
        result = {
            "status": "ready",
            "reason": "ready",
            "generation_id": checkpoint["generation_id"],
            "source_id": checkpoint["source_id"],
            "producer_run_id": checkpoint["last_observation"]["producer_run_id"],
            "processor_run_id": "70000000001-2",
            "processor_artifact_run_id": "70000000001",
            "processing_replay": False,
            "candidate_available": True,
        }
        contents = {
            "composed-candidate.registry.json": candidate_bytes,
            "ready-scope.registry.json": b"{}\n",
            "semantic-diff.json": b"{}\n",
            "regeneration-queue.json": b"{}\n",
            "quarantine.json": b"{}\n",
            "composition-receipt.json": RUNNER.canonical_json(composition),
            "upstream-catalogue-enrichment-evidence.json": b"{}\n",
            "upstream-catalogue-processing-result.json": RUNNER.canonical_json(result),
        }
        digests = []
        for name in RUNNER.REQUIRED_PROCESSOR_FILES:
            payload = contents[name]
            (bundle / name).write_bytes(payload)
            digests.append({"path": name, "sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload)})
        checkpoint["output_digests"] = digests
        checkpoint["output_artifact"].update({
            "artifact_id": "123456",
            "expires_at": self.expiry,
            "bundle_manifest_sha256": hashlib.sha256(RUNNER.canonical_json(digests)).hexdigest(),
        })
        # B archives before Actions binds artifact metadata and an exact idle
        # replay advances only the heartbeat in the durable checkpoint.
        uploaded_copy = copy.deepcopy(checkpoint)
        uploaded_copy["output_artifact"]["artifact_id"] = None
        uploaded_copy["output_artifact"]["expires_at"] = "2026-10-30T00:00:00Z"
        uploaded_copy["last_heartbeat_at"] = uploaded_copy["observed_at"]
        self.seal(uploaded_copy)
        checkpoint["last_heartbeat_at"] = "2026-10-03T00:05:00Z"
        self.seal(checkpoint)
        (bundle / "upstream-catalogue-checkpoint-receipt.json").write_bytes(
            RUNNER.canonical_json(uploaded_copy),
        )
        return bundle, checkpoint, uploaded_copy

    def historical_link_contract_bundle(
        self,
        root: pathlib.Path,
    ) -> tuple[pathlib.Path, dict, dict[str, bytes], dict]:
        fixture_path = (
            pathlib.Path(__file__).parent
            / "fixtures/upstream_catalogue/legacy-link-contract-composer-9fa015c.json"
        )
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        payloads: dict[str, bytes] = {}
        for name, record in fixture["payloads"].items():
            payload = base64.b64decode(record["base64"], validate=True)
            self.assertEqual(len(payload), record["bytes"])
            self.assertEqual(hashlib.sha256(payload).hexdigest(), record["sha256"])
            payloads[name] = payload

        composition = json.loads(payloads["composition-receipt.json"])
        generation_inputs = composition["input_digests"]
        checkpoint = self.checkpoint(
            candidate_sha256=generation_inputs["candidate"]["sha256"],
            baseline_sha256=generation_inputs["baseline"]["sha256"],
        )
        outcome = fixture["enrichment_evidence"]["worker_outcomes"][0]
        checkpoint["detail_records"] = [{
            "id": outcome["api_key"]["id"],
            "status": outcome["status"],
            "source_sha256": outcome["source_sha256"],
            "guide_sha256": outcome["guide_sha256"],
            "failure_diagnostic": copy.deepcopy(outcome["failure_diagnostic"]),
            "link_metadata": copy.deepcopy(outcome["link_metadata"]),
        }]
        checkpoint["detail_queue_cursor"] = 1

        evidence_bytes = (
            json.dumps(
                fixture["enrichment_evidence"], ensure_ascii=False, indent=2, sort_keys=True,
            ) + "\n"
        ).encode("utf-8")
        self.assertEqual(
            hashlib.sha256(evidence_bytes).hexdigest(),
            composition["input_digests"]["enrichment_evidence"]["sha256"],
        )
        result = {
            "status": "ready",
            "reason": "ready",
            "generation_id": checkpoint["generation_id"],
            "source_id": checkpoint["source_id"],
            "producer_run_id": checkpoint["last_observation"]["producer_run_id"],
            "processor_run_id": "70000000001-2",
            "processor_artifact_run_id": "70000000001",
            "processing_replay": False,
            "candidate_available": True,
        }
        payloads["upstream-catalogue-enrichment-evidence.json"] = evidence_bytes
        payloads["upstream-catalogue-processing-result.json"] = RUNNER.canonical_json(result)

        bundle = root / "historical-link-contract-bundle"
        bundle.mkdir()
        digests = []
        for name in RUNNER.REQUIRED_PROCESSOR_FILES:
            payload = payloads[name]
            (bundle / name).write_bytes(payload)
            digests.append({
                "path": name,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "bytes": len(payload),
            })
        checkpoint["output_digests"] = digests
        checkpoint["output_artifact"].update({
            "artifact_id": "123456",
            "expires_at": self.expiry,
            "bundle_manifest_sha256": hashlib.sha256(RUNNER.canonical_json(digests)).hexdigest(),
        })
        uploaded_copy = copy.deepcopy(checkpoint)
        uploaded_copy["output_artifact"]["artifact_id"] = None
        uploaded_copy["output_artifact"]["expires_at"] = "2026-10-30T00:00:00Z"
        uploaded_copy["last_heartbeat_at"] = uploaded_copy["observed_at"]
        self.seal(uploaded_copy)
        checkpoint["last_heartbeat_at"] = "2026-10-03T00:05:00Z"
        self.seal(checkpoint)
        (bundle / "upstream-catalogue-checkpoint-receipt.json").write_bytes(
            RUNNER.canonical_json(uploaded_copy),
        )
        return bundle, checkpoint, payloads, fixture

    def ready_bundle_with_worker_pending_composition(
        self,
        root: pathlib.Path,
        *,
        retain_worker_pending: int = 1,
    ) -> tuple[pathlib.Path, dict, dict]:
        bundle, checkpoint, _uploaded = self.ready_bundle(root)
        candidate_path = bundle / "composed-candidate.registry.json"
        candidate_sha = RUNNER.file_sha256(candidate_path)
        applied = [{"provider": "data.go.kr", "id": "applied-1"}]
        pending = [
            {"provider": "data.go.kr", "id": "pending-deletion-1"},
            {"provider": "data.go.kr", "id": "pending-worker-1"},
        ]
        quarantined = [{"provider": "data.go.kr", "id": "quarantined-1"}]
        (bundle / "semantic-diff.json").write_bytes(RUNNER.canonical_json({
            "applied_api_keys": applied,
            "retained_pending_api_keys": pending,
            "quarantined_api_keys": quarantined,
            "api_decisions": [{"api_key": str(index)} for index in range(4)],
        }))
        output_names = (
            "composed-candidate.registry.json", "ready-scope.registry.json",
            "semantic-diff.json", "regeneration-queue.json", "quarantine.json",
        )
        outputs = {}
        for name in output_names:
            path = bundle / name
            payload = path.read_bytes()
            outputs[name] = {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}

        generation_inputs = checkpoint["generation_inputs"]
        input_digests = {
            "baseline": {"bytes": 24, "sha256": generation_inputs["baseline_sha256"]},
            "candidate": {"bytes": candidate_path.stat().st_size, "sha256": candidate_sha},
        }
        for name in (
            "full_diff", "refresh_evidence", "provider_index", "source_policy",
            "registry_schema", "provider_index_schema", "diff_schema",
            "refresh_evidence_schema", "enrichment_evidence_schema", "composer",
            "receipt_schema",
        ):
            input_digests[name] = {"bytes": 1, "sha256": hashlib.sha256(name.encode()).hexdigest()}
        accept_new_count = 2 if retain_worker_pending == 0 else 1
        composition = {
            "schema_version": "datapan.catalogue-composition-receipt.v1",
            "producer": {
                "repository": self.repository,
                "run_id": "70000000001",
                "run_url": "https://github.com/StatPan/datapan-registry/actions/runs/70000000001",
            },
            "input_digests": input_digests,
            "status": "ready_scoped",
            "scope": {
                "full_scope_fresh": False,
                "publication_allowed": False,
                "global_counts": {
                    "api_records": {"baseline_candidate_union": 4},
                    "dispositions": {
                        "accept_new": accept_new_count,
                        "retain_deletion_pending": 1,
                        "retain_worker_pending": retain_worker_pending,
                        "quarantine": 1,
                    },
                },
                "applied_api_keys": applied,
                "retained_pending_api_keys": pending,
                "quarantined_api_keys": quarantined,
            },
            "outputs": outputs,
        }
        (bundle / "composition-receipt.json").write_bytes(RUNNER.canonical_json(composition))

        digests = []
        for name in RUNNER.REQUIRED_PROCESSOR_FILES:
            path = bundle / name
            digests.append({"path": name, "sha256": RUNNER.file_sha256(path), "bytes": path.stat().st_size})
        checkpoint["output_digests"] = digests
        checkpoint["output_artifact"]["bundle_manifest_sha256"] = hashlib.sha256(
            RUNNER.canonical_json(digests),
        ).hexdigest()
        uploaded_copy = copy.deepcopy(checkpoint)
        uploaded_copy["output_artifact"]["artifact_id"] = None
        uploaded_copy["output_artifact"]["expires_at"] = "2026-10-30T00:00:00Z"
        uploaded_copy["last_heartbeat_at"] = uploaded_copy["observed_at"]
        self.seal(uploaded_copy)
        checkpoint["last_heartbeat_at"] = "2026-10-03T00:05:00Z"
        self.seal(checkpoint)
        (bundle / "upstream-catalogue-checkpoint-receipt.json").write_bytes(
            RUNNER.canonical_json(uploaded_copy),
        )
        return bundle, checkpoint, uploaded_copy

    def ready_state(self, root: pathlib.Path, *checkpoints: dict) -> pathlib.Path:
        state_root = root / "state"
        source_root = state_root / "sources/data_go_kr"
        generation_root = source_root / "generations"
        generation_root.mkdir(parents=True)
        rows = []
        for checkpoint in checkpoints:
            checkpoint_path = generation_root / f"{checkpoint['generation_id']}.json"
            checkpoint_path.write_text(json.dumps(checkpoint), encoding="utf-8")
            rows.append({
                "generation_id": checkpoint["generation_id"],
                "status": checkpoint["status"],
                "checkpoint": checkpoint_path.name,
            })
        (source_root / "index.json").write_text(json.dumps({
            "schema_version": RUNNER.PROCESSOR_SCHEMA,
            "generations": rows,
        }), encoding="utf-8")
        return state_root

    def trusted_run(self, checkpoint: dict) -> dict:
        locator = checkpoint["output_artifact"]
        return {
            "id": int(locator["run_id"]),
            "run_attempt": 2,
            "name": RUNNER.PROCESSOR_WORKFLOW_NAME,
            "path": RUNNER.PROCESSOR_WORKFLOW_PATH,
            "repository": {"full_name": self.repository},
            "head_repository": {"full_name": self.repository},
            "head_branch": self.default_branch,
            "head_sha": self.source_sha,
            "event": "schedule",
            "status": "completed",
            "conclusion": "success",
        }

    def artifact(self, checkpoint: dict) -> dict:
        locator = checkpoint["output_artifact"]
        return {
            "id": int(locator["artifact_id"]),
            "name": locator["name"],
            "expired": False,
            "expires_at": locator["expires_at"],
            "size_in_bytes": 37,
            "workflow_run": {
                "id": int(locator["run_id"]),
                "head_sha": self.source_sha,
                "head_branch": self.default_branch,
            },
        }

    def screen_candidates(
        self, root: pathlib.Path, checkpoints: list[dict], compatibility_side_effect,
        *, bundle_sha_by_artifact_id: dict[str, str] | None = None,
        bundle_bytes_by_artifact_id: dict[str, int] | None = None,
        canonical_identity: dict[str, object] | None = None,
        already_canonical_out: list[dict[str, object]] | None = None,
        journal: dict | None = None,
        now: object | None = None,
    ) -> tuple[dict | None, list[dict[str, str]]]:
        run_by_id = {cp["output_artifact"]["run_id"]: cp for cp in checkpoints}
        artifact_by_id = {cp["output_artifact"]["artifact_id"]: cp for cp in checkpoints}

        def run_api(_root, _repository, run_id, _attempt):
            return self.trusted_run(run_by_id[run_id])

        def artifact_api(_root, _repository, _run_id, artifact_id):
            return self.artifact(artifact_by_id[artifact_id])

        def validate_bundle(checkpoint, *_args, **_kwargs):
            locator = checkpoint["output_artifact"]
            digest = (bundle_sha_by_artifact_id or {}).get(
                locator["artifact_id"],
                checkpoint["generation_inputs"]["candidate_sha256"],
            )
            registry_bytes = (bundle_bytes_by_artifact_id or {}).get(locator["artifact_id"], 37)
            return {
                "composition_receipt": {"input_digests": {}},
                "registry_path": "data/data-go-kr.registry.json",
                "registry_bytes": registry_bytes,
                "registry_sha256": digest,
                "baseline_sha256": checkpoint["generation_inputs"]["baseline_sha256"],
            }

        current_identity = canonical_identity or {
            "main_sha": self.source_sha,
            "registry_path": "data/data-go-kr.registry.json",
            "registry_bytes": 999,
            "registry_sha256": "c" * 64,
        }
        current_context = {"identity": current_identity, "rows": []}

        with (
            mock.patch.object(RUNNER, "processor_run_api", side_effect=run_api),
            mock.patch.object(RUNNER, "processor_artifact_api", side_effect=artifact_api),
            mock.patch.object(RUNNER, "download_processor_artifact", return_value=root / "downloaded-bundle"),
            mock.patch.object(RUNNER, "validate_processor_bundle", side_effect=validate_bundle),
            mock.patch.object(RUNNER, "verify_processor_input_compatibility", side_effect=compatibility_side_effect),
            mock.patch.object(RUNNER, "authenticated_current_canonical_context", return_value=current_context),
        ):
            selection_options = {
                "now": now if now is not None else RUNNER.parse_utc_timestamp("2026-10-03T00:00:00Z", "test"),
            }
            if already_canonical_out is not None:
                selection_options["already_canonical"] = already_canonical_out
            return RUNNER.select_first_eligible_processor_bundle(
                root, self.repository, checkpoints, [], journal,
                default_branch=self.default_branch,
                current_head_sha=self.source_sha,
                composition_schema={},
                composition_helper=object(),
                **selection_options,
            )

    def test_current_canonical_is_materialized_from_pinned_lfs_and_manifest_checked(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            registry_path = "data/data-go-kr.registry.json"
            payload = b'[{"provider":"data.go.kr","id":"pinned"}]\n'
            digest = hashlib.sha256(payload).hexdigest()
            manifest = {
                "source_registry": registry_path,
                "artifacts": [{
                    "path": registry_path, "kind": "registry",
                    "bytes": len(payload), "sha256": digest,
                }],
            }
            (root / "manifest.json").write_bytes(RUNNER.canonical_json(manifest))
            pointer = root / registry_path
            pointer.parent.mkdir(parents=True)
            pointer.write_text(
                f"version https://git-lfs.github.com/spec/v1\noid sha256:{digest}\nsize {len(payload)}\n",
                encoding="ascii",
            )
            materialized = root / ".datapan/current-canonical" / registry_path
            command_calls: list[tuple[str, ...]] = []
            committed_manifest_bytes = [(root / "manifest.json").read_bytes()]
            committed_pointer_bytes = [pointer.read_bytes()]

            def fake_command(argv: tuple[str, ...], cwd: pathlib.Path, **_kwargs: object) -> subprocess.CompletedProcess[str]:
                command_calls.append(argv)
                if argv[:3] == ("git", "rev-parse", "HEAD"):
                    return subprocess.CompletedProcess(argv, 0, f"{self.source_sha}\n", "")
                if argv[:3] == ("git", "ls-remote", "--heads"):
                    return subprocess.CompletedProcess(argv, 0, f"{self.source_sha}\trefs/heads/main\n", "")
                if argv[:2] == ("git", "show") and argv[2] == f"{self.source_sha}:manifest.json":
                    return subprocess.CompletedProcess(argv, 0, committed_manifest_bytes[0].decode("utf-8"), "")
                if argv[:2] == ("git", "show") and argv[2] == f"{self.source_sha}:{registry_path}":
                    return subprocess.CompletedProcess(argv, 0, committed_pointer_bytes[0].decode("ascii"), "")
                if "materialize-canonical-registry.py" in argv[1]:
                    self.assertNotIn("--backend", argv)
                    self.assertNotIn("--candidate-commit", argv)
                    pathlib.Path(argv[argv.index("--output") + 1]).parent.mkdir(parents=True, exist_ok=True)
                    pathlib.Path(argv[argv.index("--output") + 1]).write_bytes(payload)
                    return subprocess.CompletedProcess(argv, 0, "", "")
                raise AssertionError(f"unexpected command: {argv}")

            with mock.patch.object(RUNNER, "command", side_effect=fake_command):
                identity = RUNNER.authenticated_current_canonical_registry(root, self.source_sha)
            self.assertEqual(identity, {
                "main_sha": self.source_sha,
                "manifest_sha256": hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest(),
                "registry_path": registry_path,
                "registry_bytes": len(payload),
                "registry_sha256": digest,
            })
            self.assertEqual(materialized.read_bytes(), payload)
            self.assertEqual(command_calls.count(("git", "ls-remote", "--heads", "origin", "refs/heads/main")), 2)

            changed = copy.deepcopy(manifest)
            changed["artifacts"][0]["bytes"] = len(payload) + 1
            changed["artifacts"][0]["sha256"] = "0" * 64
            tampered_working = RUNNER.canonical_json(changed)
            (root / "manifest.json").write_bytes(tampered_working)
            with mock.patch.object(RUNNER, "command", side_effect=fake_command):
                with self.assertRaisesRegex(RUNNER.PromotionError, "working bytes do not match the pinned main commit"):
                    RUNNER.authenticated_current_canonical_registry(root, self.source_sha)

            for field, invalid in (("bytes", len(payload) + 1), ("sha256", "0" * 64)):
                with self.subTest(field=field):
                    changed = copy.deepcopy(manifest)
                    changed["artifacts"][0][field] = invalid
                    committed_manifest_bytes[0] = RUNNER.canonical_json(changed)
                    committed_pointer_bytes[0] = (
                        "version https://git-lfs.github.com/spec/v1\n"
                        f"oid sha256:{changed['artifacts'][0]['sha256']}\n"
                        f"size {changed['artifacts'][0]['bytes']}\n"
                    ).encode("ascii")
                    (root / "manifest.json").write_bytes(committed_manifest_bytes[0])
                    materialized.unlink()
                    with mock.patch.object(RUNNER, "command", side_effect=fake_command):
                        with self.assertRaisesRegex(RUNNER.PromotionError, "current canonical registry bytes do not match"):
                            RUNNER.authenticated_current_canonical_registry(root, self.source_sha)

    def test_checkpoint_recomputes_generation_identity_after_resealing(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            schema = self.schema(pathlib.Path(raw))
            checkpoint = self.checkpoint()
            RUNNER.verify_processor_checkpoint(checkpoint, schema)

            resealed = copy.deepcopy(checkpoint)
            resealed["generation_inputs"]["observation_failure_sha256"] = "9" * 64
            self.seal(resealed)
            with self.assertRaisesRegex(RUNNER.PromotionError, "generation id does not bind"):
                RUNNER.verify_processor_checkpoint(resealed, schema)

            crossed_source = copy.deepcopy(checkpoint)
            crossed_source["source_id"] = "other_source"
            self.seal(crossed_source)
            with self.assertRaisesRegex(RUNNER.PromotionError, "source identity is inconsistent"):
                RUNNER.verify_processor_checkpoint(crossed_source, schema)

            crossed_scope = copy.deepcopy(checkpoint)
            crossed_scope["generation_inputs"]["source_scope"] = "other_scope"
            crossed_scope["generation_id"] = hashlib.sha256(
                RUNNER.canonical_json(crossed_scope["generation_inputs"]),
            ).hexdigest()
            self.seal(crossed_scope)
            with self.assertRaisesRegex(RUNNER.PromotionError, "source identity is inconsistent"):
                RUNNER.verify_processor_checkpoint(crossed_scope, schema)

    def test_real_ready_bundle_allows_only_artifact_binding_and_idle_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            bundle, checkpoint, _uploaded = self.ready_bundle(root)
            RUNNER.verify_processor_checkpoint(checkpoint, self.schema(root))
            helper = mock.Mock()
            validated = RUNNER.validate_processor_bundle(checkpoint, bundle, {}, helper)
            self.assertEqual(validated["status"], "ready")
            self.assertEqual(validated["registry_sha256"], checkpoint["generation_inputs"]["candidate_sha256"])
            helper.validate_composition.assert_called_once()

    def test_real_ready_bundle_calls_diagnostic_output_authenticator_after_composition(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            bundle, checkpoint, _uploaded = self.ready_bundle(root)
            diagnostics = [{
                "api_key": {"provider": "data.go.kr", "id": "19000003"},
                "worker_status": "quarantined",
                "source_sha256": "1" * 64,
                "guide_sha256": None,
                "worker_outcome_sha256": "2" * 64,
                "detail_status": "legacy_detail_unknown",
                "next_action": "inspect_bound_validation_evidence",
            }]
            helper = mock.Mock()
            with (
                mock.patch.object(RUNNER, "validate_processor_link_metadata", return_value=diagnostics),
                mock.patch.object(RUNNER, "processor_composer_source_identity", return_value=None),
                mock.patch.object(RUNNER, "validate_processor_contract_diagnostic_outputs") as authenticate,
            ):
                validated = RUNNER.validate_processor_bundle(
                    checkpoint, bundle, {}, helper, root=SCRIPT.parents[1],
                    producer_head_sha=self.source_sha,
                    defer_seoul_declaration=True,
                )

            helper.validate_composition.assert_called_once()
            authenticate.assert_called_once_with(bundle, diagnostics, encoding="projected")
            self.assertEqual(validated["contract_diagnostics"], diagnostics)

    def test_actual_c_bundle_accepts_authentic_historical_composer_bytes_unchanged(self) -> None:
        repository_root = pathlib.Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as raw:
            temp_root = pathlib.Path(raw)
            bundle, checkpoint, payloads, fixture = self.historical_link_contract_bundle(temp_root)
            before = {name: (bundle / name).read_bytes() for name in RUNNER.REQUIRED_PROCESSOR_FILES}
            RUNNER.verify_processor_checkpoint(checkpoint, self.schema(temp_root))
            composition_schema = RUNNER.load_object(
                repository_root / "schemas/datapan.catalogue-composition-receipt.v1.schema.json",
            )
            composition_helper = RUNNER.load_canonical_update_pr(repository_root)
            producer_commit = fixture["provenance"]["producer_commit"]
            self.assertEqual(
                RUNNER.processor_composer_source_identity(repository_root, producer_commit),
                RUNNER.HISTORICAL_LINK_CONTRACT_COMPOSER,
            )
            validated = RUNNER.validate_processor_bundle(
                checkpoint, bundle, composition_schema, composition_helper,
                root=repository_root, producer_head_sha=producer_commit,
                defer_seoul_declaration=True,
            )
            self.assertEqual(validated["status"], "ready")
            self.assertEqual(validated["registry_sha256"], hashlib.sha256(
                payloads["composed-candidate.registry.json"],
            ).hexdigest())
            self.assertEqual(len(validated["contract_diagnostics"]), 1)
            self.assertEqual(validated["contract_diagnostics"][0]["detail_status"], "legacy_detail_unknown")
            self.assertEqual(
                {name: (bundle / name).read_bytes() for name in RUNNER.REQUIRED_PROCESSOR_FILES},
                before,
            )

            for label, identity in {
                "missing_head": None,
                "unavailable_head": None,
                "receipt_head_mismatch": {"bytes": 1, "sha256": "a" * 64},
            }.items():
                with self.subTest(case=label), mock.patch.object(
                    RUNNER, "processor_composer_source_identity", return_value=identity,
                ):
                    with self.assertRaises(RUNNER.PromotionError):
                        RUNNER.validate_processor_bundle(
                            checkpoint, bundle, composition_schema, composition_helper,
                            root=repository_root,
                            producer_head_sha=None if label == "missing_head" else "f" * 40,
                            defer_seoul_declaration=True,
                        )

    def test_current_composer_projects_the_same_legacy_worker_input_strictly(self) -> None:
        repository_root = pathlib.Path(__file__).parents[1]
        fixture = json.loads((
            pathlib.Path(__file__).parent
            / "fixtures/upstream_catalogue/legacy-link-contract-composer-9fa015c.json"
        ).read_text(encoding="utf-8"))
        composer = RUNNER.load_module(
            repository_root / "scripts/compose-upstream-catalogue-candidate.py",
            "current_composer_same_legacy_worker_input_test",
        )
        baseline = copy.deepcopy(fixture["baseline"])
        candidate = copy.deepcopy(fixture["candidate"])
        evidence = copy.deepcopy(fixture["enrichment_evidence"])
        baseline_bytes = composer.stable_json_bytes(baseline)
        candidate_bytes = composer.stable_json_bytes(candidate)
        evidence_bytes = composer.stable_json_bytes(evidence)
        old_receipt = json.loads(base64.b64decode(
            fixture["payloads"]["composition-receipt.json"]["base64"], validate=True,
        ))
        input_digests = copy.deepcopy(old_receipt["input_digests"])
        current_composer_bytes = (repository_root / RUNNER.PROCESSOR_COMPOSITION_INPUTS["composer"]).read_bytes()
        input_digests.update({
            "baseline": {"bytes": len(baseline_bytes), "sha256": hashlib.sha256(baseline_bytes).hexdigest()},
            "candidate": {"bytes": len(candidate_bytes), "sha256": hashlib.sha256(candidate_bytes).hexdigest()},
            "enrichment_evidence": {
                "bytes": len(evidence_bytes), "sha256": hashlib.sha256(evidence_bytes).hexdigest(),
            },
            "composer": {
                "bytes": len(current_composer_bytes),
                "sha256": hashlib.sha256(current_composer_bytes).hexdigest(),
            },
        })
        result = composer.compose_registries(
            baseline, candidate,
            {"adapters": [{"hosts": ["link.example.gov", "data.seoul.go.kr"]}]},
            baseline_sha256=input_digests["baseline"]["sha256"],
            candidate_sha256=input_digests["candidate"]["sha256"],
            provider_index_sha256=evidence["provider_index_sha256"],
            enrichment_evidence=evidence,
            registry_schema=RUNNER.load_object(repository_root / "schemas/datapan.specs.v1.schema.json"),
        )
        current_payloads = composer.build_bundle(
            result, input_digests=input_digests,
            run_id="70000000001",
            run_url="https://github.com/StatPan/datapan-registry/actions/runs/70000000001",
        )
        self.assertEqual(
            RUNNER.authenticate_contract_diagnostic_encoding(
                json.loads(current_payloads["composition-receipt.json"]),
                input_digests["composer"],
            ),
            "projected",
        )
        with tempfile.TemporaryDirectory() as raw:
            bundle = pathlib.Path(raw)
            for name, payload in current_payloads.items():
                (bundle / name).write_bytes(payload)
            (bundle / "upstream-catalogue-enrichment-evidence.json").write_bytes(evidence_bytes)
            outcome = evidence["worker_outcomes"][0]
            checkpoint = {
                "detail_records": [{
                    "id": outcome["api_key"]["id"],
                    "status": outcome["status"],
                    "source_sha256": outcome["source_sha256"],
                    "guide_sha256": outcome["guide_sha256"],
                    "failure_diagnostic": copy.deepcopy(outcome["failure_diagnostic"]),
                    "link_metadata": copy.deepcopy(outcome["link_metadata"]),
                }],
            }
            diagnostics = RUNNER.validate_processor_link_metadata(
                checkpoint, bundle, root=repository_root, validate_seoul=False,
            )
            RUNNER.validate_processor_contract_diagnostic_outputs(bundle, diagnostics)
            self.assertEqual(diagnostics[0]["detail_status"], "legacy_detail_unknown")
            for name, collection in (
                ("semantic-diff.json", "api_decisions"),
                ("regeneration-queue.json", "items"),
                ("quarantine.json", "items"),
            ):
                rows = json.loads((bundle / name).read_bytes())[collection]
                row = next(item for item in rows if item["api_key"] == outcome["api_key"])
                self.assertEqual(row["contract_failure_status"], "legacy_detail_unknown")
                self.assertEqual(row["next_action"], "inspect_bound_validation_evidence")
                self.assertRegex(row["worker_outcome_sha256"], r"^[a-f0-9]{64}$")

            stripped = {
                name: json.loads((bundle / name).read_bytes())
                for name in ("semantic-diff.json", "regeneration-queue.json", "quarantine.json")
            }
            for name, collection in (
                ("semantic-diff.json", "api_decisions"),
                ("regeneration-queue.json", "items"),
                ("quarantine.json", "items"),
            ):
                row = next(item for item in stripped[name][collection] if item["api_key"] == outcome["api_key"])
                for field in RUNNER.CONTRACT_DIAGNOSTIC_PROJECTION_FIELDS:
                    row.pop(field, None)
                (bundle / name).write_bytes(RUNNER.canonical_json(stripped[name]))
            with self.assertRaises(RUNNER.PromotionError):
                RUNNER.validate_processor_contract_diagnostic_outputs(bundle, diagnostics)

    def test_real_validator_rejects_worker_pending_count_mismatch(self) -> None:
        repository_root = pathlib.Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            bundle, checkpoint, _uploaded = self.ready_bundle_with_worker_pending_composition(
                root, retain_worker_pending=0,
            )
            composition_schema = RUNNER.load_object(
                repository_root / "schemas/datapan.catalogue-composition-receipt.v1.schema.json",
            )
            composition_helper = RUNNER.load_canonical_update_pr(repository_root)
            with self.assertRaisesRegex(RUNNER.PromotionError, "did not admit a valid ready_scoped") as raised:
                RUNNER.validate_processor_bundle(checkpoint, bundle, composition_schema, composition_helper)
            self.assertIsNotNone(raised.exception.__cause__)
            self.assertIn("pending/quarantine counts disagree", str(raised.exception.__cause__))

    def test_resealed_checkpoint_mutations_outside_delivery_fields_are_rejected(self) -> None:
        mutations = (
            ("observed_at", lambda checkpoint: checkpoint.update(observed_at="2026-10-02T18:00:00Z")),
            ("last_observation", lambda checkpoint: checkpoint["last_observation"].update(observed_at="2026-10-02T18:00:00Z")),
            ("input_artifacts", lambda checkpoint: checkpoint["input_artifacts"][0].update(evidence_sha256="8" * 64)),
            ("outcome", lambda checkpoint: checkpoint["outcome"].update(detail_retry_count=1)),
        )
        for label, mutate in mutations:
            with self.subTest(field=label), tempfile.TemporaryDirectory() as raw:
                root = pathlib.Path(raw)
                bundle, checkpoint, _uploaded = self.ready_bundle(root)
                mutate(checkpoint)
                self.seal(checkpoint)
                RUNNER.verify_processor_checkpoint(checkpoint, self.schema(root))
                with self.assertRaisesRegex(RUNNER.PromotionError, "immutable durable generation state"):
                    RUNNER.validate_processor_bundle(checkpoint, bundle, {}, mock.Mock())

    def test_resealed_uploaded_copy_cannot_rebind_observation_or_input_artifacts(self) -> None:
        for field in ("last_observation", "input_artifacts"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as raw:
                root = pathlib.Path(raw)
                bundle, checkpoint, uploaded = self.ready_bundle(root)
                if field == "last_observation":
                    uploaded[field]["observed_at"] = "2026-10-02T18:00:00Z"
                else:
                    uploaded[field][0]["evidence_sha256"] = "8" * 64
                self.seal(uploaded)
                (bundle / "upstream-catalogue-checkpoint-receipt.json").write_bytes(
                    RUNNER.canonical_json(uploaded),
                )
                with self.assertRaisesRegex(RUNNER.PromotionError, "immutable durable generation state"):
                    RUNNER.validate_processor_bundle(checkpoint, bundle, {}, mock.Mock())

    def test_uploaded_heartbeat_must_be_between_observation_and_durable_replay(self) -> None:
        for heartbeat in ("2026-10-02T16:59:59Z", "2026-10-03T00:06:00Z"):
            with self.subTest(heartbeat=heartbeat), tempfile.TemporaryDirectory() as raw:
                root = pathlib.Path(raw)
                bundle, checkpoint, uploaded = self.ready_bundle(root)
                uploaded["last_heartbeat_at"] = heartbeat
                self.seal(uploaded)
                (bundle / "upstream-catalogue-checkpoint-receipt.json").write_bytes(
                    RUNNER.canonical_json(uploaded),
                )
                with self.assertRaisesRegex(RUNNER.PromotionError, "heartbeat is outside"):
                    RUNNER.validate_processor_bundle(checkpoint, bundle, {}, mock.Mock())

    def test_composition_receipt_requires_exact_baseline_and_candidate_fields(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            candidate_bytes = b'{"candidate":true}\n'
            candidate_sha = hashlib.sha256(candidate_bytes).hexdigest()
            checkpoint = self.checkpoint(candidate_sha256=candidate_sha)
            baseline_sha = checkpoint["generation_inputs"]["baseline_sha256"]
            unrelated_digest = hashlib.sha256(b"elsewhere in the receipt").hexdigest()
            receipt_digests = {
                "baseline": {"bytes": 1, "sha256": unrelated_digest},
                "candidate": {"bytes": 1, "sha256": unrelated_digest},
                "full_diff": {"bytes": 1, "sha256": baseline_sha},
                "refresh_evidence": {"bytes": 1, "sha256": candidate_sha},
            }
            bundle, checkpoint, _uploaded = self.ready_bundle(root, input_digests=receipt_digests)
            with self.assertRaisesRegex(RUNNER.PromotionError, "exact original baseline digest"):
                RUNNER.validate_processor_bundle(checkpoint, bundle, {}, mock.Mock())

    def test_trusted_processor_run_binds_exact_workflow_attempt_and_head(self) -> None:
        run = {
            "id": 70000000001,
            "run_attempt": 2,
            "name": RUNNER.PROCESSOR_WORKFLOW_NAME,
            "path": RUNNER.PROCESSOR_WORKFLOW_PATH + "@main",
            "repository": {"full_name": self.repository},
            "head_repository": {"full_name": self.repository},
            "head_branch": self.default_branch,
            "head_sha": self.source_sha,
            "event": "workflow_run",
            "status": "completed",
            "conclusion": "success",
        }
        accepted = RUNNER.validate_trusted_processor_run(
            run, repository=self.repository, run_id="70000000001", attempt="2",
            default_branch=self.default_branch, expected_head_sha=self.source_sha,
        )
        self.assertEqual(accepted["head_sha"], self.source_sha)
        for field, value in (
            ("path", ".github/workflows/other.yml@main"),
            ("repository", {"full_name": "Attacker/other"}),
            ("event", "pull_request"),
            ("head_sha", "d" * 40),
            ("run_attempt", 1),
            ("head_branch", "feature"),
            ("conclusion", "failure"),
        ):
            changed = dict(run)
            changed[field] = value
            with self.subTest(field=field), self.assertRaises(RUNNER.PromotionError):
                RUNNER.validate_trusted_processor_run(
                    changed, repository=self.repository, run_id="70000000001", attempt="2",
                    default_branch=self.default_branch, expected_head_sha=self.source_sha,
                )

    def test_artifact_metadata_must_match_id_attempt_run_and_expiry(self) -> None:
        checkpoint = self.checkpoint()
        run = {"head_sha": self.source_sha, "head_branch": self.default_branch}
        artifact = {
            "id": 123456,
            "name": "upstream-catalogue-processing-70000000001-2",
            "expired": False,
            "expires_at": self.expiry,
            "size_in_bytes": 37,
            "workflow_run": {"id": 70000000001, "head_sha": self.source_sha, "head_branch": self.default_branch},
        }
        valid = RUNNER.validate_processor_artifact_metadata(
            artifact, checkpoint, run, repository=self.repository,
            now=RUNNER.parse_utc_timestamp("2026-10-03T00:00:00Z", "test"),
        )
        self.assertEqual(valid["id"], 123456)
        for field, value in (
            ("id", 123457),
            ("name", "upstream-catalogue-processing-70000000001-1"),
            ("expired", True),
            ("expires_at", "2026-10-30T00:00:00Z"),
        ):
            changed = dict(artifact)
            changed[field] = value
            with self.subTest(field=field), self.assertRaises(RUNNER.PromotionError):
                RUNNER.validate_processor_artifact_metadata(
                    changed, checkpoint, run, repository=self.repository,
                    now=RUNNER.parse_utc_timestamp("2026-10-03T00:00:00Z", "test"),
                )

    def test_download_requires_exact_archive_size_and_file_contract(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            archive_path = root / "fixture.zip"
            names = set(RUNNER.REQUIRED_PROCESSOR_FILES) | {"upstream-catalogue-checkpoint-receipt.json"}
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for name in names:
                    archive.writestr(name, b"{}")
            payload = archive_path.read_bytes()
            metadata = {"id": 123456, "size_in_bytes": len(payload), "digest": "sha256:" + hashlib.sha256(payload).hexdigest()}
            with mock.patch.object(RUNNER, "gh_rest_bytes", return_value=payload):
                output = RUNNER.download_processor_artifact(root, self.repository, metadata, root / ".datapan/bundle")
            self.assertEqual(set(path.name for path in output.iterdir()), names)
            with mock.patch.object(RUNNER, "gh_rest_bytes", return_value=payload):
                with self.assertRaisesRegex(RUNNER.PromotionError, "byte count"):
                    RUNNER.download_processor_artifact(
                        root, self.repository, {**metadata, "size_in_bytes": len(payload) + 1}, root / ".datapan/bad-bundle",
                    )

class OwnedPRRefreshRecoveryTests(unittest.TestCase):
    repository = "StatPan/datapan-registry"
    source_id = "data_go_kr"
    scope = "aggregate_supported_catalog"
    generation_id = "generation-same"
    old_head = "b" * 40
    new_head = "c" * 40
    branch = "automation/canonical-update/data-go-kr-0123456789ab"
    pr_number = 652

    def receipts(self) -> tuple[dict, dict]:
        owner = PR_HELPER.owner_id(self.repository, self.source_id, self.scope)
        old_candidate = {
            "repository": self.repository, "source_id": self.source_id,
            "scope": self.scope, "generation_id": self.generation_id,
            "head_sha": self.old_head, "manifest_sha256": "a" * 64,
            "registry_sha256": "d" * 64,
            "registry_path": "data/data-go-kr.registry.json",
            "registry_bytes": 1,
            "composition_receipt_sha256": "f" * 64,
        }
        old_body = f"{PR_HELPER.body_marker(owner, self.generation_id)}\n\nOld payload.\n"
        old = {
            "schema_version": PR_HELPER.SCHEMA_VERSION,
            "status": "pending-review", "action": "create",
            "candidate": old_candidate,
            "ownership": {
                "owner_id": owner, "branch": self.branch,
                "expected_head_sha": self.old_head,
                "body_sha256": hashlib.sha256(old_body.encode()).hexdigest(),
                "body": old_body, "issue_number": 651,
            },
            "pr": {"number": self.pr_number, "state": "open"},
            "acknowledgements": [{"status": "pending-review", "observed_at": "2026-10-03T00:00:00Z"}],
        }
        new = copy.deepcopy(old)
        new["status"] = "prepared"
        new["action"] = "refresh_owned"
        new["candidate"]["head_sha"] = self.new_head
        new["candidate"]["registry_sha256"] = "e" * 64
        new_body = f"{PR_HELPER.body_marker(owner, self.generation_id)}\n\nUpdated payload.\n"
        new["ownership"]["expected_head_sha"] = self.old_head
        new["ownership"]["body_sha256"] = hashlib.sha256(new_body.encode()).hexdigest()
        new["ownership"]["body"] = new_body
        new["acknowledgements"] = []
        new["refresh_from"] = PR_HELPER.revision_reference(old)
        return old, new

    def journal(self, old: dict, new: dict) -> dict:
        schema = json.loads((pathlib.Path(__file__).parents[1] / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json").read_text())
        journal = PR_HELPER.append_journal_record(
            None, old, repository=self.repository, observed_at="2026-10-03T00:00:00Z",
        )
        journal = PR_HELPER.append_journal_record(
            journal, new, repository=self.repository, observed_at="2026-10-03T00:01:00Z",
        )
        PR_HELPER.validate_journal(journal, schema)
        return journal

    def readbacks(self) -> dict[str, dict]:
        old, new = self.receipts()
        return {
            "before-push": {"head": self.old_head, "body": old["ownership"]["body"]},
            "after-push-before-body": {"head": self.new_head, "body": old["ownership"]["body"]},
            "after-body-edit": {"head": self.new_head, "body": new["ownership"]["body"]},
        }

    def github_list_row(
        self, body: str, head: str, *, number: int | None = None,
        state: str = "open", generation_id: str | None = None,
        head_ref: str | None = None,
    ) -> dict:
        owner = PR_HELPER.owner_id(self.repository, self.source_id, self.scope)
        return {
            "number": self.pr_number if number is None else number,
            "state": state, "owner_id": owner,
            "generation_id": generation_id or self.generation_id,
            "head_sha": head, "body": body, "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "head_ref": head_ref or self.branch, "base_ref": "main",
        }

    def github_api_readback(
        self, body: str, head: str, *, number: int | None = None,
        generation_id: str | None = None, head_ref: str | None = None,
    ) -> dict:
        owner = PR_HELPER.owner_id(self.repository, self.source_id, self.scope)
        return {
            "number": self.pr_number if number is None else number,
            "state": "OPEN", "body": body,
            "headRefName": head_ref or self.branch, "headRefOid": head, "baseRefName": "main",
            "repository": self.repository, "headRepository": self.repository,
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "owner_id": owner, "generation_id": generation_id or self.generation_id,
        }

    def owned_receipt(
        self, *, state: str, number: int, generation_id: str,
        head: str, registry_sha: str,
    ) -> dict:
        owner = PR_HELPER.owner_id(self.repository, self.source_id, self.scope)
        candidate = {
            "repository": self.repository, "source_id": self.source_id,
            "scope": self.scope, "generation_id": generation_id,
            "head_sha": head, "manifest_sha256": "a" * 64,
            "registry_sha256": registry_sha,
        }
        branch = PR_HELPER.automation_branch(candidate, "create")
        body = f"{PR_HELPER.body_marker(owner, generation_id)}\n\nPayload {registry_sha[:8]}.\n"
        return {
            "schema_version": PR_HELPER.SCHEMA_VERSION,
            "status": "pending-review" if state == "open" else "closed",
            "action": "create", "candidate": candidate,
            "ownership": {
                "owner_id": owner, "branch": branch,
                "expected_head_sha": head,
                "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
                "body": body, "issue_number": 651,
            },
            "pr": {"number": number, "state": state},
            "acknowledgements": ([{"status": "pending-review", "observed_at": "2026-10-03T00:00:00Z"}]
                                 if state == "open" else []),
        }

    def actual_adopted_same_payload_refresh(self) -> tuple[dict, dict, dict]:
        """Build the source-refresh route from the frozen real #686 recovery fixture."""
        fixture = PreparedCreateRecoveryTests().fixture()
        prepared = fixture["state"]["records"][0]
        root = pathlib.Path("/read-only/issue-689-real-686-refresh")
        with (
            mock.patch.object(RUNNER, "gh_open_prs", return_value=fixture["open_pr_rows"]),
            mock.patch.object(RUNNER, "gh_pr_readback", return_value=fixture["pull_request_readback"]),
            mock.patch.object(PR_HELPER, "load_materializer", return_value=object()),
            mock.patch.object(PR_HELPER, "remote_ref_sha", return_value=fixture["remote_branch_sha"]),
            mock.patch.object(RUNNER, "persist_journal_record"),
        ):
            adopted, number = RUNNER.reconcile_prepared_create_pr(
                root, self.repository, prepared, PR_HELPER,
                **PreparedCreateRecoveryTests().args(prepared),
                journal_source_base_sha=PreparedCreateRecoveryTests.controller_head,
                observed_at="2026-10-03T10:00:00Z",
                run_url="https://github.com/StatPan/datapan-registry/actions/runs/37101245239/attempts/4",
            )
        self.assertEqual(number, 686)
        self.assertEqual(adopted["status"], "pending-review")
        # The native #693 adoption route must bind the receipt before it can
        # serve as a source-refresh predecessor.
        self.assertEqual(adopted["ownership"]["expected_head_sha"], adopted["candidate"]["head_sha"])
        self.assertNotEqual(adopted["ownership"]["expected_head_sha"], "0" * 40)

        target_main = "60042f6be0e8e593830e7b2433974e814f4a0a55"
        successor_head = "d" * 40
        successor = copy.deepcopy(adopted)
        successor["status"] = "prepared"
        successor["action"] = "refresh_owned"
        successor["acknowledgements"] = []
        successor["candidate"]["base_sha"] = target_main
        successor["candidate"]["head_sha"] = successor_head
        successor["candidate"]["manifest_sha256"] = "2" * 64
        successor["candidate"]["payload_readback"]["source_sha"] = successor_head
        successor["candidate"]["payload_readback"]["manifest_sha256"] = "2" * 64
        successor["ownership"]["expected_head_sha"] = adopted["candidate"]["head_sha"]
        successor["refresh_from"] = PR_HELPER.revision_reference(adopted)
        successor["refresh_target_main_sha"] = target_main
        successor["ownership"]["body"] = PR_HELPER.render_pr_body(
            successor["candidate"], successor["ownership"]["owner_id"],
        )
        successor["ownership"]["body_sha256"] = hashlib.sha256(
            successor["ownership"]["body"].encode("utf-8"),
        ).hexdigest()
        journal = PR_HELPER.append_journal_record(
            None, adopted, repository=self.repository, observed_at="2026-10-03T10:00:00Z",
        )
        journal = PR_HELPER.append_journal_record(
            journal, successor, repository=self.repository, observed_at="2026-10-03T10:01:00Z",
        )
        schema = json.loads((pathlib.Path(__file__).parents[1] / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json").read_text())
        PR_HELPER.validate_journal(journal, schema)
        return fixture, adopted, successor

    def test_body_edit_ambiguous_response_uses_fresh_exact_readback_before_ack(self) -> None:
        fixture, predecessor, intent = self.actual_adopted_same_payload_refresh()
        current_main = "f" * 40
        first = dict(fixture["pull_request_readback"])
        first["headRefOid"] = intent["candidate"]["head_sha"]
        first["body"] = predecessor["ownership"]["body"]
        fresh = dict(first)
        fresh["body"] = intent["ownership"]["body"]
        temp_root = tempfile.TemporaryDirectory(prefix="issue-689-refresh-reread-")
        self.addCleanup(temp_root.cleanup)
        root = pathlib.Path(temp_root.name)
        state_sha = "9" * 40
        with (
            mock.patch.object(RUNNER, "assert_remote_main_sha", side_effect=lambda _root, sha: self.assertEqual(sha, current_main)) as main_check,
            mock.patch.object(RUNNER, "command", side_effect=RUNNER.PromotionError("gh edit response lost after server acceptance")) as edit,
            mock.patch.object(RUNNER, "gh_pr_readback", return_value=fresh) as reread,
            mock.patch.object(RUNNER, "persist_journal_record") as persist,
        ):
            acknowledged = RUNNER.complete_prepared_refresh(
                root, self.repository, intent, predecessor, PR_HELPER, first,
                controller_head_sha=current_main,
                journal_source_base_sha=current_main,
                expected_state_sha=state_sha,
                observed_at="2026-10-03T10:02:00Z",
                run_url="https://github.com/StatPan/datapan-registry/actions/runs/37109999999/attempts/1",
            )
        self.assertEqual(acknowledged["status"], "pending-review")
        self.assertEqual(acknowledged["candidate"], intent["candidate"])
        self.assertEqual(acknowledged["ownership"]["expected_head_sha"], intent["candidate"]["head_sha"])
        edit.assert_called_once()
        reread.assert_called_once_with(root, self.repository, predecessor["pr"]["number"])
        self.assertEqual(main_check.call_count, 2)
        persist.assert_called_once()
        self.assertEqual(persist.call_args.kwargs["expected_state_sha"], state_sha)
        self.assertEqual(persist.call_args.kwargs["supersede_from"], PR_HELPER.revision_reference(predecessor))
        self.assertEqual(persist.call_args.args[2], acknowledged)

    def test_refresh_edit_readback_and_state_cas_fail_closed_on_drift(self) -> None:
        fixture, predecessor, intent = self.actual_adopted_same_payload_refresh()
        current_main = "f" * 40
        first = dict(fixture["pull_request_readback"])
        first["headRefOid"] = intent["candidate"]["head_sha"]
        first["body"] = predecessor["ownership"]["body"]
        exact = dict(first)
        exact["body"] = intent["ownership"]["body"]
        drifted = dict(exact)
        drifted["body"] += "unowned edit\n"

        for label, observed, persist_error, error_pattern in (
            ("old_body_after_ambiguous_edit", first, None, "body edit did not read back"),
            ("human_body_edit", drifted, None, "human_head_change_or_body_change"),
            ("state_cas_conflict", exact, RUNNER.PromotionError("promotion state compare-and-swap conflict"), "compare-and-swap conflict"),
        ):
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory(prefix="issue-689-refresh-fail-closed-") as raw:
                    with (
                        mock.patch.object(RUNNER, "assert_remote_main_sha", side_effect=lambda _root, sha: self.assertEqual(sha, current_main)),
                        mock.patch.object(RUNNER, "command", side_effect=RUNNER.PromotionError("gh edit response lost")),
                        mock.patch.object(RUNNER, "gh_pr_readback", return_value=observed),
                        mock.patch.object(RUNNER, "persist_journal_record", side_effect=persist_error) as persist,
                    ):
                        with self.assertRaisesRegex(RUNNER.PromotionError, error_pattern):
                            RUNNER.complete_prepared_refresh(
                                pathlib.Path(raw), self.repository, intent, predecessor, PR_HELPER, first,
                                controller_head_sha=current_main,
                                journal_source_base_sha=current_main,
                                expected_state_sha="9" * 40,
                                observed_at="2026-10-03T10:04:00Z",
                                run_url="https://github.com/StatPan/datapan-registry/actions/runs/37109999999/attempts/1",
                            )
                    self.assertEqual(persist.call_count, 1 if label == "state_cas_conflict" else 0)

    def test_legacy_predecessor_reference_is_preserved_when_refresh_is_finalized(self) -> None:
        fixture, predecessor, intent = self.actual_adopted_same_payload_refresh()
        legacy_ref = dict(intent["refresh_from"])
        legacy_ref.pop("manifest_sha256", None)
        intent["refresh_from"] = legacy_ref
        journal = PR_HELPER.append_journal_record(
            None, predecessor, repository=self.repository, observed_at="2026-10-03T10:00:00Z",
        )
        journal = PR_HELPER.append_journal_record(
            journal, intent, repository=self.repository, observed_at="2026-10-03T10:01:00Z",
        )
        schema = json.loads((pathlib.Path(__file__).parents[1] / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json").read_text())
        PR_HELPER.validate_journal(journal, schema)
        observed = dict(fixture["pull_request_readback"])
        observed["headRefOid"] = intent["candidate"]["head_sha"]
        observed["body"] = intent["ownership"]["body"]

        def append_exact(_root: pathlib.Path, _base: str, receipt: dict, *, observed_at: str, supersede_from: dict, expected_state_sha: str) -> None:
            self.assertEqual(supersede_from, legacy_ref)
            self.assertEqual(expected_state_sha, "9" * 40)
            updated = PR_HELPER.append_journal_record(
                journal, receipt, repository=self.repository, observed_at=observed_at,
                supersede_from=supersede_from,
            )
            PR_HELPER.validate_journal(updated, schema)

        with (
            mock.patch.object(RUNNER, "assert_remote_main_sha") as main_check,
            mock.patch.object(RUNNER, "persist_journal_record", side_effect=append_exact) as persist,
        ):
            refreshed = RUNNER.complete_prepared_refresh(
                pathlib.Path("/read-only/legacy-refresh"), self.repository,
                intent, predecessor, PR_HELPER, observed,
                controller_head_sha="f" * 40,
                journal_source_base_sha="f" * 40,
                expected_state_sha="9" * 40,
                observed_at="2026-10-03T10:02:00Z",
                run_url="https://github.com/StatPan/datapan-registry/actions/runs/37109999999/attempts/1",
            )
        self.assertEqual(refreshed["status"], "pending-review")
        persist.assert_called_once()
        main_check.assert_called_once_with(pathlib.Path("/read-only/legacy-refresh"), "f" * 40)

    def test_ordinary_refresh_keeps_legacy_prepared_predecessor_compatibility(self) -> None:
        predecessor, intent = self.receipts()
        predecessor["status"] = "prepared"
        for receipt in (predecessor, intent):
            receipt["candidate"]["registry_path"] = "data/registry.json"
            receipt["candidate"]["registry_bytes"] = 1
        intent["candidate"]["generation_id"] = "generation-next"
        intent["candidate"]["registry_sha256"] = "1" * 64
        intent["candidate"]["composition_receipt_sha256"] = "2" * 64
        intent["ownership"]["body"] = (
            f"{PR_HELPER.body_marker(intent['ownership']['owner_id'], intent['candidate']['generation_id'])}"
            "\n\nA new B generation produced this payload.\n"
        )
        intent["ownership"]["body_sha256"] = hashlib.sha256(intent["ownership"]["body"].encode()).hexdigest()
        observed = self.github_api_readback(intent["ownership"]["body"], intent["candidate"]["head_sha"], generation_id="generation-next")
        with (
            mock.patch.object(RUNNER, "assert_remote_main_sha") as main_check,
            mock.patch.object(RUNNER, "persist_journal_record") as persist,
        ):
            refreshed = RUNNER.complete_prepared_refresh(
                pathlib.Path("/read-only/legacy-prepared-predecessor"), self.repository,
                intent, predecessor, PR_HELPER, observed,
                controller_head_sha="f" * 40,
                journal_source_base_sha="f" * 40,
                expected_state_sha="9" * 40,
                observed_at="2026-10-03T10:05:00Z",
                run_url="https://github.com/StatPan/datapan-registry/actions/runs/37109999999/attempts/1",
            )
        self.assertEqual(refreshed["status"], "pending-review")
        self.assertEqual(refreshed["candidate"]["generation_id"], "generation-next")
        main_check.assert_called_once_with(pathlib.Path("/read-only/legacy-prepared-predecessor"), "f" * 40)
        persist.assert_called_once()

    def test_exact_refresh_crash_phases_recover_same_owned_pr_without_duplicate(self) -> None:
        candidate = {
            "repository": self.repository, "source_id": self.source_id,
            "scope": self.scope, "generation_id": self.generation_id,
            "head_sha": self.new_head, "manifest_sha256": "a" * 64,
            "registry_sha256": "e" * 64,
        }
        for expected_phase, snapshot in self.readbacks().items():
            with self.subTest(phase=expected_phase):
                old, target = self.receipts()
                journal = self.journal(old, target)
                listed = self.github_list_row(snapshot["body"], snapshot["head"])
                existing, issue_number = RUNNER.existing_pr_rows(
                    journal, [listed], PR_HELPER, candidate,
                )
                self.assertEqual(len(existing), 1)
                self.assertEqual(existing[0]["number"], self.pr_number)
                self.assertEqual(issue_number, 651)
                observed = self.github_api_readback(snapshot["body"], snapshot["head"])
                RUNNER.validate_existing_pr_api_readback(observed, journal, existing, PR_HELPER)

    def test_same_payload_source_successor_requires_exact_head_lookup(self) -> None:
        old, new = self.receipts()
        new["candidate"]["registry_sha256"] = old["candidate"]["registry_sha256"]
        target_main = "d" * 40
        new["candidate"]["base_sha"] = target_main
        new["refresh_from"] = PR_HELPER.revision_reference(old)
        new["refresh_target_main_sha"] = target_main
        journal = self.journal(old, new)

        with self.assertRaisesRegex(RUNNER.PromotionError, "payload lookup is ambiguous"):
            RUNNER.journal_record_for(
                journal, self.source_id, self.scope, self.generation_id,
                old["candidate"]["registry_sha256"],
            )
        self.assertEqual(
            RUNNER.journal_record_for(
                journal, self.source_id, self.scope, self.generation_id,
                old["candidate"]["registry_sha256"], candidate_head_sha=self.old_head,
            ),
            old,
        )
        self.assertEqual(
            RUNNER.journal_record_for(
                journal, self.source_id, self.scope, self.generation_id,
                new["candidate"]["registry_sha256"], candidate_head_sha=self.new_head,
            ),
            new,
        )

    def test_trusted_source_refresh_intent_binds_target_main_in_all_crash_phases(self) -> None:
        old, new = self.receipts()
        target_main = "e" * 40
        new["candidate"]["base_sha"] = target_main
        new["refresh_from"] = PR_HELPER.revision_reference(old)
        new["refresh_target_main_sha"] = target_main
        normalized = self.github_api_readback(old["ownership"]["body"], self.old_head)
        self.assertEqual(RUNNER.refresh_pr_phase(new, old, normalized, PR_HELPER), "before-push")
        new["candidate"]["base_sha"] = "f" * 40
        with self.assertRaisesRegex(RUNNER.PromotionError, "exact trusted target main"):
            RUNNER.refresh_pr_phase(new, old, normalized, PR_HELPER)

    def test_predecessor_readback_routes_to_prepared_refresh_phase(self) -> None:
        predecessor, target = self.receipts()
        journal = self.journal(predecessor, target)
        existing = [{"revision_ref": PR_HELPER.revision_reference(predecessor)}]
        observed = self.github_api_readback(
            target["ownership"]["body"], self.new_head,
        )

        with mock.patch.object(RUNNER, "refresh_pr_phase", return_value="after-body-edit") as refresh_phase:
            RUNNER.validate_existing_pr_api_readback(observed, journal, existing, PR_HELPER)

        refresh_phase.assert_called_once_with(target, predecessor, observed, PR_HELPER)
    def test_human_head_or_body_drift_fails_closed_during_refresh_recovery(self) -> None:
        old, target = self.receipts()
        journal = self.journal(old, target)
        candidate = {
            "repository": self.repository, "source_id": self.source_id,
            "scope": self.scope, "generation_id": self.generation_id,
            "head_sha": self.new_head, "manifest_sha256": "a" * 64,
            "registry_sha256": "e" * 64,
        }
        changed_snapshots = (
            {"head": "f" * 40, "body": old["ownership"]["body"]},
            {"head": self.new_head, "body": old["ownership"]["body"] + "Human edit.\n"},
        )
        for snapshot in changed_snapshots:
            with self.subTest(head=snapshot["head"], body=snapshot["body"][-12:]):
                listed = self.github_list_row(snapshot["body"], snapshot["head"])
                with self.assertRaisesRegex(RUNNER.PromotionError, "human_head_change_or_body_change"):
                    RUNNER.existing_pr_rows(journal, [listed], PR_HELPER, candidate)

    def test_interrupted_pr_creation_recovers_only_exact_prepared_head_and_body(self) -> None:
        _old, prepared = self.receipts()
        prepared["action"] = "create"
        prepared["pr"]["number"] = 0
        prepared.pop("refresh_from")
        schema = json.loads((pathlib.Path(__file__).parents[1] / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json").read_text())
        journal = PR_HELPER.append_journal_record(
            None, prepared, repository=self.repository, observed_at="2026-10-03T00:00:00Z",
        )
        PR_HELPER.validate_journal(journal, schema)
        candidate = {
            "repository": self.repository, "source_id": self.source_id,
            "scope": self.scope, "generation_id": self.generation_id,
            "head_sha": self.new_head, "manifest_sha256": "a" * 64,
            "registry_sha256": "e" * 64,
        }
        listed = self.github_list_row(prepared["ownership"]["body"], self.new_head)
        existing, issue_number = RUNNER.existing_pr_rows(journal, [listed], PR_HELPER, candidate)
        self.assertEqual(len(existing), 1)
        self.assertEqual(existing[0]["number"], self.pr_number)
        self.assertEqual(issue_number, 651)
        RUNNER.validate_existing_pr_api_readback(
            self.github_api_readback(prepared["ownership"]["body"], self.new_head),
            journal, existing, PR_HELPER,
        )

        tampered = self.github_list_row(prepared["ownership"]["body"] + "human\n", self.new_head)
        with self.assertRaisesRegex(RUNNER.PromotionError, "exact prepared head/body"):
            RUNNER.existing_pr_rows(journal, [tampered], PR_HELPER, candidate)

    def test_closed_archive_routes_to_replacement_without_open_pr_readback(self) -> None:
        closed = self.owned_receipt(
            state="closed", number=650, generation_id="generation-previous",
            head="a" * 40, registry_sha="9" * 64,
        )
        candidate = {
            "repository": self.repository, "source_id": self.source_id,
            "scope": self.scope, "generation_id": self.generation_id,
            "head_sha": self.new_head, "manifest_sha256": "a" * 64,
            "registry_sha256": "e" * 64,
        }
        listed = self.github_list_row(
            closed["ownership"]["body"], closed["candidate"]["head_sha"],
            number=650, state="closed", generation_id="generation-previous",
            head_ref=closed["ownership"]["branch"],
        )
        existing, _ = RUNNER.existing_pr_rows({"records": [closed]}, [listed], PR_HELPER, candidate)

        with mock.patch.object(RUNNER, "gh_pr_readback") as readback:
            history, opened, observed, decision = RUNNER.inspect_existing_pr_route(
                pathlib.Path("."), self.repository, {"records": [closed]},
                existing, candidate, PR_HELPER,
            )

        readback.assert_not_called()
        self.assertEqual(history, existing)
        self.assertEqual(opened, [])
        self.assertIsNone(observed)
        self.assertEqual(decision["action"], "create_replacement")
        self.assertEqual(decision["supersedes_prs"], [650])
        self.assertEqual(decision["expected_head_sha"], "0" * 40)

    def test_closed_history_and_one_open_pr_route_only_open_readback_and_refresh(self) -> None:
        opened = self.owned_receipt(
            state="open", number=self.pr_number, generation_id=self.generation_id,
            head=self.old_head, registry_sha="d" * 64,
        )
        closed = self.owned_receipt(
            state="closed", number=650, generation_id="generation-previous",
            head="a" * 40, registry_sha="9" * 64,
        )
        journal = {"records": [closed, opened]}
        candidate = {
            "repository": self.repository, "source_id": self.source_id,
            "scope": self.scope, "generation_id": self.generation_id,
            "head_sha": self.new_head, "manifest_sha256": "a" * 64,
            "registry_sha256": "e" * 64,
        }
        listed_closed = self.github_list_row(
            closed["ownership"]["body"], closed["candidate"]["head_sha"],
            number=650, state="closed", generation_id="generation-previous",
            head_ref=closed["ownership"]["branch"],
        )
        listed_open = self.github_list_row(
            opened["ownership"]["body"], opened["candidate"]["head_sha"],
            number=self.pr_number, generation_id=self.generation_id,
            head_ref=opened["ownership"]["branch"],
        )
        existing, issue_number = RUNNER.existing_pr_rows(
            journal, [listed_closed, listed_open], PR_HELPER, candidate,
        )
        self.assertEqual({row["state"] for row in existing}, {"open", "closed"})
        self.assertEqual(issue_number, 651)
        api_open = self.github_api_readback(
            opened["ownership"]["body"], opened["candidate"]["head_sha"],
            number=self.pr_number, generation_id=self.generation_id,
            head_ref=opened["ownership"]["branch"],
        )

        with mock.patch.object(RUNNER, "gh_pr_readback", return_value=api_open) as readback:
            history, active, observed, decision = RUNNER.inspect_existing_pr_route(
                pathlib.Path("."), self.repository, journal, existing, candidate, PR_HELPER,
            )

        readback.assert_called_once_with(pathlib.Path("."), self.repository, self.pr_number)
        self.assertEqual(len(history), 2)
        self.assertEqual([row["number"] for row in active], [self.pr_number])
        self.assertIs(observed, api_open)
        self.assertEqual(decision["action"], "refresh_owned")
        self.assertEqual(decision["pr_number"], self.pr_number)
        self.assertEqual(decision["branch"], opened["ownership"]["branch"])

    def test_multiple_open_pr_history_still_fails_closed(self) -> None:
        first = self.owned_receipt(
            state="open", number=652, generation_id=self.generation_id,
            head=self.old_head, registry_sha="d" * 64,
        )
        second = self.owned_receipt(
            state="open", number=653, generation_id="generation-other",
            head="f" * 40, registry_sha="8" * 64,
        )
        rows = [
            self.github_list_row(
                first["ownership"]["body"], first["candidate"]["head_sha"],
                number=652, generation_id=self.generation_id,
                head_ref=first["ownership"]["branch"],
            ),
            self.github_list_row(
                second["ownership"]["body"], second["candidate"]["head_sha"],
                number=653, generation_id="generation-other",
                head_ref=second["ownership"]["branch"],
            ),
        ]
        candidate = {
            "repository": self.repository, "source_id": self.source_id,
            "scope": self.scope, "generation_id": self.generation_id,
            "head_sha": self.new_head, "manifest_sha256": "a" * 64,
            "registry_sha256": "e" * 64,
        }
        with self.assertRaisesRegex(RUNNER.PromotionError, "duplicate_open_prs"):
            RUNNER.existing_pr_rows({"records": [first, second]}, rows, PR_HELPER, candidate)


class PreparedCreateRecoveryTests(unittest.TestCase):
    fixture_path = pathlib.Path(__file__).parent / "fixtures/canonical-update-promotion/attempt-3-pr-686-recovery.json"
    controller_head = "8a1bf19aa3495fc515e24a604650da3b376d521d"

    def fixture(self) -> dict:
        return json.loads(self.fixture_path.read_text(encoding="utf-8"))

    def args(self, record: dict, **overrides: object) -> dict:
        candidate = record["candidate"]
        values = {
            "source_id": candidate["source_id"],
            "scope": candidate["scope"],
            "generation_id": candidate["generation_id"],
            "registry_path": candidate["registry_path"],
            "registry_bytes": candidate["registry_bytes"],
            "registry_sha256": candidate["registry_sha256"],
            "composition_receipt_sha256": candidate["composition_receipt_sha256"],
        }
        values.update(overrides)
        return values

    def validate(self, fixture: dict, **overrides: object) -> int:
        record = fixture["state"]["records"][0]
        values = self.args(record, **overrides)
        return RUNNER.validate_prepared_create_pr_readback(
            record, fixture["open_pr_rows"], fixture["pull_request_readback"],
            fixture["remote_branch_sha"], PR_HELPER,
            repository=record["candidate"]["repository"], **values,
        )

    def test_archived_actual_attempt_three_state_and_pr_replay_exactly(self) -> None:
        fixture = self.fixture()
        schema = json.loads((SCRIPT.parents[1] / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json").read_text(encoding="utf-8"))
        PR_HELPER.validate_journal(fixture["state"], schema)
        receipt = fixture["state"]["records"][0]
        pull = fixture["pull_request_readback"]

        self.assertEqual(fixture["provenance"]["state_branch_sha"], "b31d8b25450dadf39ff643748568726af4ce04bf")
        self.assertEqual(receipt["status"], "prepared")
        self.assertEqual(receipt["pr"], {"number": 0, "url": "", "state": "missing", "merge_commit_sha": None})
        self.assertEqual(receipt["candidate"]["base_sha"], "5aae73b9a99255397ee2807d58c324094757bf8c")
        self.assertNotEqual(receipt["candidate"]["base_sha"], self.controller_head)
        self.assertEqual(receipt["candidate"]["head_sha"], "bcc306c20c424faa9e789444e5914bf1887b930d")
        self.assertEqual(pull["baseRefOid"], receipt["candidate"]["base_sha"])
        self.assertEqual(receipt["ownership"]["issue_number"], 685)
        self.assertEqual(pull["number"], 686)
        self.assertEqual(pull["headRepository"], "StatPan/datapan-registry")
        self.assertEqual(fixture["remote_branch_sha"], receipt["candidate"]["head_sha"])
        self.assertEqual(self.validate(fixture), 686)

    def test_current_main_advance_does_not_rewrite_original_candidate_base(self) -> None:
        fixture = self.fixture()
        receipt = fixture["state"]["records"][0]
        self.assertEqual(receipt["candidate"]["base_sha"], "5aae73b9a99255397ee2807d58c324094757bf8c")
        fixture["pull_request_readback"]["baseRefOid"] = self.controller_head

        self.assertEqual(self.validate(fixture), 686)
        self.assertEqual(receipt["candidate"]["base_sha"], "5aae73b9a99255397ee2807d58c324094757bf8c")

    def test_create_replacement_uses_its_exact_owned_branch(self) -> None:
        fixture = self.fixture()
        receipt = fixture["state"]["records"][0]
        receipt["action"] = "create_replacement"
        branch = PR_HELPER.automation_branch(receipt["candidate"], "create_replacement")
        receipt["ownership"]["branch"] = branch
        fixture["open_pr_rows"][0]["head_ref"] = branch
        fixture["pull_request_readback"]["headRefName"] = branch

        self.assertEqual(self.validate(fixture), 686)

    def test_production_resolver_replays_frozen_api_reads_without_remote_writes(self) -> None:
        fixture = self.fixture()
        record = fixture["state"]["records"][0]
        root = pathlib.Path("/read-only/replay")
        materializer = object()
        with (
            mock.patch.object(RUNNER, "gh_open_prs", return_value=fixture["open_pr_rows"]) as list_prs,
            mock.patch.object(RUNNER, "gh_pr_readback", return_value=fixture["pull_request_readback"]) as read_pr,
            mock.patch.object(PR_HELPER, "load_materializer", return_value=materializer),
            mock.patch.object(PR_HELPER, "remote_ref_sha", return_value=fixture["remote_branch_sha"]) as read_branch,
            mock.patch.object(RUNNER, "persist_journal_record") as persist,
        ):
            number, observed = RUNNER.resolve_prepared_create_pr_readback(
                root, "StatPan/datapan-registry", record, PR_HELPER,
                source_id=record["candidate"]["source_id"],
                scope=record["candidate"]["scope"],
                generation_id=record["candidate"]["generation_id"],
                registry_path=record["candidate"]["registry_path"],
                registry_bytes=record["candidate"]["registry_bytes"],
                registry_sha256=record["candidate"]["registry_sha256"],
                composition_receipt_sha256=record["candidate"]["composition_receipt_sha256"],
            )

        self.assertEqual(number, 686)
        self.assertEqual(observed, fixture["pull_request_readback"])
        list_prs.assert_called_once_with(root, "StatPan/datapan-registry")
        read_pr.assert_called_once_with(root, "StatPan/datapan-registry", 686)
        read_branch.assert_called_once_with(materializer, root, "origin", f"refs/heads/{record['ownership']['branch']}")
        persist.assert_not_called()

    def test_immediate_nonzero_or_lost_create_response_uses_same_strict_readback(self) -> None:
        fixture = self.fixture()
        intent = fixture["state"]["records"][0]
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            body_path = root / "candidate-pr.md"
            body_path.write_text(intent["ownership"]["body"], encoding="utf-8")
            for label, command_patch in (
                ("nonzero", {"return_value": subprocess.CompletedProcess(["gh", "pr", "create"], 1, "", "response lost after server accepted")}),
                ("lost", {"side_effect": OSError("local gh response was lost")}),
            ):
                with self.subTest(result=label), \
                    mock.patch.object(RUNNER, "command", **command_patch) as create, \
                    mock.patch.object(RUNNER, "gh_open_prs", return_value=fixture["open_pr_rows"]), \
                    mock.patch.object(RUNNER, "gh_pr_readback", return_value=fixture["pull_request_readback"]), \
                    mock.patch.object(PR_HELPER, "load_materializer", return_value=object()), \
                    mock.patch.object(PR_HELPER, "remote_ref_sha", return_value=fixture["remote_branch_sha"]), \
                    mock.patch.object(RUNNER, "persist_journal_record") as persist:
                    receipt, number = RUNNER.create_pr_then_reconcile_prepared_create(
                        root, "StatPan/datapan-registry", intent, PR_HELPER,
                        **self.args(intent), journal_source_base_sha=self.controller_head,
                        observed_at="2026-10-03T09:00:00Z",
                        run_url="https://github.com/StatPan/datapan-registry/actions/runs/37109999999/attempts/1",
                        body_path=body_path,
                    )
                self.assertEqual(number, 686)
                self.assertEqual(receipt["status"], "pending-review")
                self.assertEqual(receipt["candidate"], intent["candidate"])
                expected_ownership = copy.deepcopy(intent["ownership"])
                expected_ownership["expected_head_sha"] = intent["candidate"]["head_sha"]
                self.assertEqual(receipt["ownership"], expected_ownership)
                create.assert_called_once()
                self.assertIn(1, create.call_args.kwargs["allowed_returncodes"])
                persist.assert_called_once()
                self.assertEqual(persist.call_args.args[1], self.controller_head)

    def test_every_identity_and_proof_guard_fails_closed(self) -> None:
        mutations = (
            ("repository", lambda f: f["pull_request_readback"].__setitem__("repository", "Elsewhere/repo"), {}),
            ("head repository", lambda f: f["pull_request_readback"].__setitem__("headRepository", "Elsewhere/repo"), {}),
            ("base branch", lambda f: f["pull_request_readback"].__setitem__("baseRefName", "release"), {}),
            ("candidate base", lambda f: f["state"]["records"][0]["candidate"].__setitem__("base_sha", "1" * 40), {}),
            ("branch", lambda f: f["pull_request_readback"].__setitem__("headRefName", "other-branch"), {}),
            ("candidate head", lambda f: f["state"]["records"][0]["candidate"].__setitem__("head_sha", "2" * 40), {}),
            ("body bytes", lambda f: f["pull_request_readback"].__setitem__("body", f["pull_request_readback"]["body"] + "Human edit.\n"), {}),
            ("merge commit type", lambda f: f["pull_request_readback"].__setitem__("mergeCommit", "not-an-object"), {}),
            ("merge commit digest", lambda f: f["pull_request_readback"].__setitem__("mergeCommit", {"oid": "invalid"}), {}),
            ("body digest", lambda f: f["state"]["records"][0]["ownership"].__setitem__("body_sha256", "3" * 64), {}),
            ("owner", lambda f: f["state"]["records"][0]["ownership"].__setitem__("owner_id", "not-the-owner"), {}),
            ("generation", lambda f: f["pull_request_readback"].__setitem__("body", f["pull_request_readback"]["body"].replace("generation=66a2", "generation=76a2")), {}),
            ("issue", lambda f: (f["state"]["records"][0]["ownership"].__setitem__("issue_number", 686), f["state"]["records"][0]["ownership"].__setitem__("issue_url", "https://github.com/StatPan/datapan-registry/issues/686")), {}),
            ("remote branch SHA", lambda f: f.__setitem__("remote_branch_sha", "4" * 40), {}),
            ("LFS proof", lambda f: f["state"]["records"][0]["candidate"]["payload_readback"].__setitem__("lfs_oid", "5" * 64), {}),
            ("source checks", lambda f: f["state"]["records"][0]["checks"].__setitem__("release", "failed"), {}),
            ("validation evidence", lambda f: f["state"]["records"][0]["validation_evidence"][0].__setitem__("exit_code", 1), {}),
            ("processor generation", lambda f: None, {"generation_id": "7" * 64}),
            ("processor payload", lambda f: None, {"registry_sha256": "8" * 64}),
            ("branch list row", lambda f: f["open_pr_rows"][0].__setitem__("head_ref", "other-branch"), {}),
            ("base branch list row", lambda f: f["open_pr_rows"][0].__setitem__("base_ref", "release"), {}),
            ("list head sha", lambda f: f["open_pr_rows"][0].__setitem__("head_sha", "9" * 40), {}),
            ("list body bytes", lambda f: f["open_pr_rows"][0].__setitem__("body", f["open_pr_rows"][0]["body"] + "Human edit.\n"), {}),
        )
        for name, mutate, overrides in mutations:
            with self.subTest(guard=name):
                fixture = self.fixture()
                mutate(fixture)
                with self.assertRaises(RUNNER.PromotionError):
                    self.validate(fixture, **overrides)

    def test_zero_closed_and_duplicate_open_readbacks_fail_closed(self) -> None:
        fixture = self.fixture()
        closed = self.fixture()
        closed["open_pr_rows"][0]["state"] = "closed"
        with self.assertRaisesRegex(RUNNER.PromotionError, "exactly one open PR"):
            self.validate(closed)

        duplicate = self.fixture()
        duplicate["open_pr_rows"].append(copy.deepcopy(duplicate["open_pr_rows"][0]))
        duplicate["open_pr_rows"][1]["number"] = 687
        with self.assertRaisesRegex(RUNNER.PromotionError, "exactly one open PR"):
            self.validate(duplicate)

        with self.assertRaisesRegex(RUNNER.PromotionError, "exactly one open PR"):
            RUNNER.validate_prepared_create_pr_readback(
                fixture["state"]["records"][0], [], fixture["pull_request_readback"],
                fixture["remote_branch_sha"], PR_HELPER,
                repository="StatPan/datapan-registry", **self.args(fixture["state"]["records"][0]),
            )

    def test_cas_conflict_is_retryable_without_recreating_or_changing_candidate(self) -> None:
        fixture = self.fixture()
        intent = fixture["state"]["records"][0]
        original_candidate = copy.deepcopy(intent["candidate"])
        root = pathlib.Path("/read-only/retry")
        with (
            mock.patch.object(RUNNER, "gh_open_prs", return_value=fixture["open_pr_rows"]),
            mock.patch.object(RUNNER, "gh_pr_readback", return_value=fixture["pull_request_readback"]),
            mock.patch.object(PR_HELPER, "load_materializer", return_value=object()),
            mock.patch.object(PR_HELPER, "remote_ref_sha", return_value=fixture["remote_branch_sha"]),
            mock.patch.object(RUNNER, "persist_journal_record", side_effect=[RUNNER.PromotionError("CAS conflict"), None]) as persist,
        ):
            with self.assertRaisesRegex(RUNNER.PromotionError, "CAS conflict"):
                RUNNER.reconcile_prepared_create_pr(
                    root, "StatPan/datapan-registry", intent, PR_HELPER,
                    **self.args(intent), journal_source_base_sha=self.controller_head,
                    observed_at="2026-10-03T09:10:00Z",
                    run_url="https://github.com/StatPan/datapan-registry/actions/runs/37109999999/attempts/1",
                )
            recovered, number = RUNNER.reconcile_prepared_create_pr(
                root, "StatPan/datapan-registry", intent, PR_HELPER,
                **self.args(intent), journal_source_base_sha=self.controller_head,
                observed_at="2026-10-03T09:11:00Z",
                run_url="https://github.com/StatPan/datapan-registry/actions/runs/37109999999/attempts/2",
            )

        self.assertEqual(number, 686)
        self.assertEqual(recovered["status"], "pending-review")
        self.assertEqual(recovered["candidate"], original_candidate)
        self.assertEqual(intent["candidate"], original_candidate)
        self.assertEqual(persist.call_count, 2)







class PayloadReadbackProofTests(unittest.TestCase):
    COMMON = {
        "status": "verified", "repository": "StatPan/datapan-registry",
        "source_sha": "a" * 40, "manifest_sha256": "b" * 64,
        "path": "data/data-go-kr.registry.json", "bytes": 123, "sha256": "c" * 64,
        "policy_path": "policy/registry-distribution.json",
    }

    def validate(self, payload: dict) -> None:
        RUNNER.validate_payload_readback_proof(
            payload, repository="StatPan/datapan-registry", head_sha="a" * 40,
            manifest_sha256="b" * 64, registry_path="data/data-go-kr.registry.json",
            registry_bytes=123, registry_sha256="c" * 64,
        )

    def test_accepts_hugging_face_and_legacy_proofs(self) -> None:
        self.validate({**self.COMMON, "provider": "huggingface-dataset",
                       "revision": "d" * 40, "readback": "anonymous_hf_resolve_sha256_verified"})
        self.validate({**self.COMMON, "provider": "github-git-lfs", "remote": "origin",
                       "lfs_oid": "c" * 64, "readback": "isolated_lfs_storage_verified"})

    def test_rejects_hf_proof_without_immutable_revision(self) -> None:
        for revision in ("0" * 40, "d" * 39, None):
            payload = {**self.COMMON, "provider": "huggingface-dataset",
                       "revision": revision, "readback": "anonymous_hf_resolve_sha256_verified"}
            with self.subTest(revision=revision):
                with self.assertRaisesRegex(RUNNER.PromotionError, "Hugging Face payload proof"):
                    self.validate(payload)


if __name__ == "__main__":
    unittest.main()
