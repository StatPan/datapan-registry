from __future__ import annotations

import copy
import importlib.util
import json
import os
import pathlib
import re
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest
import datetime as dt
import hashlib
import zipfile

import yaml


ROOT = pathlib.Path(__file__).resolve().parents[1]
STATE_TOOL = ROOT / "scripts" / "upstream-catalogue-state-branch.py"
PROCESSOR_SCRIPT = ROOT / "scripts" / "process-upstream-catalogue-candidate.py"
WORKFLOW = ROOT / ".github" / "workflows" / "upstream-catalogue-process.yml"
REPOSITORY = "StatPan/datapan-registry"
BRANCH = "automation/upstream-catalogue-state"
STATE_ROOT = ".datapan/upstream-catalogue-state"

PROCESSOR_SPEC = importlib.util.spec_from_file_location("workflow_replay_processor", PROCESSOR_SCRIPT)
assert PROCESSOR_SPEC and PROCESSOR_SPEC.loader
PROCESSOR = importlib.util.module_from_spec(PROCESSOR_SPEC)
PROCESSOR_SPEC.loader.exec_module(PROCESSOR)


def git(path: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(path), *args], text=True, capture_output=True,
    )
    if check and result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result


def write_exact_replay_fixture(
    repo: pathlib.Path, *, older_admitted: bool = False,
) -> dict[str, object]:
    """Create two real state commits and the exact receipt consumed by bundle_check."""
    state_repo = repo / "state-repo"
    state_repo.mkdir()
    git(state_repo, "init", "-b", BRANCH)
    git(state_repo, "config", "user.name", "fixture")
    git(state_repo, "config", "user.email", "fixture@example.test")
    candidate_sha = "2" * 64
    evidence_sha = "3" * 64
    artifact_sha = "4" * 64
    observed_at = "2026-10-01T10:00:00Z"
    prior_heartbeat = "2026-10-07T01:00:00Z"
    current_heartbeat = "2026-10-07T01:01:00Z"
    producer_run_id = "37548691739" if older_admitted else "37548691738"
    delivered_run_id = "37548691738"
    processor_run_id = "777-2"
    processor_artifact_run_id = "777"
    generation_inputs = {
        "source_id": "data_go_kr",
        "source_scope": "aggregate_supported_catalog",
        "baseline_sha256": "6" * 64,
        "candidate_sha256": candidate_sha,
        "observation_failure_sha256": None,
        "policy_sha256": "7" * 64,
        "adapter_revision": "8" * 64,
        "generator_revision": "9" * 64,
        "extractor_revision": "a" * 64,
    }
    generation_id = PROCESSOR._object_sha256(generation_inputs) if older_admitted else "1" * 64
    admission = {
        "admission_id": PROCESSOR.admission_id(producer_run_id, 1, evidence_sha),
        "producer_run_id": producer_run_id,
        "run_attempt": 1,
        "head_sha": "5" * 40,
        "run_started_at": "2026-10-01T09:55:00Z",
        "artifact_id": "654321",
        "artifact_name": f"upstream-catalog-refresh-{producer_run_id}",
        "artifact_expires_at": "2026-11-01T00:00:00Z",
        "artifact_digest_sha256": artifact_sha,
        "artifact_size_bytes": 1234,
        "refresh_evidence_sha256": evidence_sha,
        "observed_at": observed_at,
        "generation_id": generation_id,
        "candidate_sha256": candidate_sha,
        "admitted_at": observed_at,
    }
    delivered_admission = None
    if older_admitted:
        delivered_admission = copy.deepcopy(admission)
        delivered_admission.update({
            "admission_id": PROCESSOR.admission_id(delivered_run_id, 1, "e" * 64),
            "producer_run_id": delivered_run_id,
            "run_started_at": "2026-10-01T09:50:00Z",
            "artifact_id": "654320",
            "artifact_name": f"upstream-catalog-refresh-{delivered_run_id}",
            "artifact_expires_at": "2026-11-02T00:00:00Z",
            "artifact_digest_sha256": "f" * 64,
            "artifact_size_bytes": 1233,
            "refresh_evidence_sha256": "e" * 64,
            "admitted_at": "2026-10-01T09:58:00Z",
        })
    prior = PROCESSOR.seal_checkpoint({
        "schema_version": PROCESSOR.CHECKPOINT_SCHEMA,
        "source_id": "data_go_kr",
        "source_scope": "aggregate_supported_catalog",
        "generation_id": generation_id,
        "generation_inputs": generation_inputs,
        "observed_at": observed_at,
        "last_observation": {
            "observed_at": observed_at,
            "producer_run_id": producer_run_id,
            "refresh_evidence_sha256": evidence_sha,
            "collection_status": "success",
            "execution_mode": "live",
        },
        "observation_count": 1,
        "last_heartbeat_at": prior_heartbeat,
        "last_progress_at": prior_heartbeat,
        "status": "ready",
        "attempts_consumed": 24,
        "attempts_by_id": {"15163486": 2},
        "detail_retry_reset_ids": [],
        "request_reservation": None,
        "detail_records": [],
        "detail_queue_cursor": 17,
        "output_digests": [{"path": "composition-receipt.json", "sha256": "b" * 64, "bytes": 321}],
        "output_artifact": {
            "repository": REPOSITORY,
            "run_id": "700",
            "name": "upstream-catalogue-processing-700-1",
            "artifact_id": "7654321",
            "expires_at": "2026-11-01T00:00:00Z",
            "bundle_manifest_sha256": "c" * 64,
        },
        "input_artifacts": [{
            "run_id": producer_run_id,
            "name": f"upstream-catalog-refresh-{producer_run_id}",
            "artifact_id": "654321",
            "expires_at": "2026-11-01T00:00:00Z",
            "candidate_sha256": candidate_sha,
            "evidence_sha256": evidence_sha,
            "diff_sha256": "d" * 64,
        }],
        "lease": None,
        "fencing_token": 4,
        "outcome": {"reason": "ready_scoped"},
    })
    schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text(encoding="utf-8"))
    PROCESSOR.verify_checkpoint(prior, schema)
    prior_index = {
        "schema_version": PROCESSOR.CHECKPOINT_SCHEMA,
        "generations": [{
            "generation_id": generation_id,
            "status": "ready",
            "checkpoint": f"{generation_id}.json",
            "updated_at": prior_heartbeat,
            "candidate_sha256": candidate_sha,
        }],
        "detail_queue_cursor": 17,
        "detail_retry_state": {},
    }
    if older_admitted:
        prior_index["generations"].append({
            "generation_id": "0" * 64,
            "status": "ready",
            "checkpoint": f"{'0' * 64}.json",
            "updated_at": prior_heartbeat,
            "candidate_sha256": "c" * 64,
        })
    if delivered_admission is not None:
        PROCESSOR.add_admission(prior_index, delivered_admission, now=observed_at)
    PROCESSOR.add_admission(prior_index, admission, now=observed_at)
    generation_rel = pathlib.Path(STATE_ROOT) / "sources/data_go_kr/generations" / f"{generation_id}.json"
    index_rel = pathlib.Path(STATE_ROOT) / "sources/data_go_kr/index.json"
    for relative, value in ((generation_rel, prior), (index_rel, prior_index)):
        path = state_repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
    marker = state_repo / STATE_ROOT / "state-root.json"
    marker.write_text(json.dumps({
        "schema_version": "datapan.upstream-catalogue-state-root.v1",
        "repository": REPOSITORY,
        "source_id": "data_go_kr",
        "state_root": STATE_ROOT,
    }) + "\n", encoding="utf-8")
    git(state_repo, "add", STATE_ROOT)
    git(state_repo, "commit", "-m", "seed exact replay state")
    old_sha = git(state_repo, "rev-parse", "HEAD").stdout.strip()

    current = copy.deepcopy(prior)
    current["last_heartbeat_at"] = current_heartbeat
    PROCESSOR.seal_checkpoint(current)
    current_index = copy.deepcopy(prior_index)
    current_index["generations"][0]["updated_at"] = current_heartbeat
    (state_repo / generation_rel).write_text(json.dumps(current, sort_keys=True) + "\n", encoding="utf-8")
    (state_repo / index_rel).write_text(json.dumps(current_index, sort_keys=True) + "\n", encoding="utf-8")
    git(state_repo, "add", STATE_ROOT)
    git(state_repo, "commit", "-m", "persist authenticated exact replay")
    claim_sha = git(state_repo, "rev-parse", "HEAD").stdout.strip()
    result = {
        "status": "idle",
        "reason": "exact_producer_delivery_replay",
        "processing_replay": True,
        "candidate_available": False,
        "source_id": "data_go_kr",
        "producer_run_id": delivered_run_id if older_admitted else producer_run_id,
        "processor_run_id": processor_run_id,
        "processor_artifact_run_id": processor_artifact_run_id,
    }
    expected_delivery = None
    if delivered_admission is None:
        receipt = PROCESSOR.build_replay_persistence_receipt(
            prior_checkpoint=prior,
            current_checkpoint=current,
            prior_index=prior_index,
            current_index=current_index,
            result=result,
            state_head_sha=old_sha,
            checkpoint_schema=schema,
        )
    else:
        expected_delivery = {
            "producer_run_id": delivered_admission["producer_run_id"],
            "run_attempt": delivered_admission["run_attempt"],
            "artifact_id": delivered_admission["artifact_id"],
            "head_sha": delivered_admission["head_sha"],
            "artifact_digest_sha256": delivered_admission["artifact_digest_sha256"],
        }
        receipt = PROCESSOR.build_older_admitted_replay_persistence_receipt(
            prior_checkpoint=prior,
            current_checkpoint=current,
            prior_index=prior_index,
            current_index=current_index,
            result=result,
            state_head_sha=old_sha,
            delivered_admission_id=delivered_admission["admission_id"],
            expected_delivery=expected_delivery,
            checkpoint_schema=schema,
        )
    output_root = repo / "datapan-registry/.datapan/ci/upstream-catalogue-processing"
    output_root.mkdir(parents=True)
    (output_root / "upstream-catalogue-processing-result.json").write_text(
        json.dumps(result, sort_keys=True) + "\n", encoding="utf-8",
    )
    (output_root / "upstream-catalogue-checkpoint-receipt.json").write_text(
        json.dumps(current, sort_keys=True) + "\n", encoding="utf-8",
    )
    (output_root / PROCESSOR.REPLAY_PERSISTENCE_RECEIPT).write_text(
        json.dumps(receipt, sort_keys=True) + "\n", encoding="utf-8",
    )
    bootstrap_scripts = repo / "bootstrap/scripts"
    bootstrap_schemas = repo / "bootstrap/schemas"
    bootstrap_contracts = repo / "bootstrap/contracts/provider-operation-declarations"
    bootstrap_scripts.mkdir(parents=True)
    bootstrap_schemas.mkdir(parents=True)
    bootstrap_contracts.mkdir(parents=True)
    shutil.copy2(PROCESSOR_SCRIPT, bootstrap_scripts / PROCESSOR_SCRIPT.name)
    for name in (
        "upstream_catalogue_handoff.py",
        "upstream_catalogue_expiry.py",
        "upstream_catalogue_derivation.py",
        "generate-batch-link-detail-registry-patches.py",
        "seoul_oa109_operation_declaration.py",
    ):
        shutil.copy2(ROOT / "scripts" / name, bootstrap_scripts / name)
    shutil.copy2(
        ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json",
        bootstrap_schemas / "datapan.upstream-catalogue-checkpoint.v1.schema.json",
    )
    for name in (
        "data-go-kr-15056854-oa-109-search-last-train-time.v1.json",
        "data-go-kr-15056854-historical-subject-0085.v1.json",
    ):
        shutil.copy2(ROOT / "contracts/provider-operation-declarations" / name, bootstrap_contracts / name)
    return {
        "old_sha": old_sha,
        "claim_sha": claim_sha,
        "result": result,
        "receipt": receipt,
        "output_root": output_root,
        "processor_run_id": processor_run_id,
        "processor_artifact_run_id": processor_artifact_run_id,
        "producer_run_id": delivered_run_id if older_admitted else producer_run_id,
        "latest_producer_run_id": producer_run_id,
        "delivered_run_id": delivered_run_id if older_admitted else producer_run_id,
        "expected_delivery": expected_delivery,
    }


class StateBranchWorkflowFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="catalogue-state-workflow-")
        self.root = pathlib.Path(self.temp.name)
        self.remote = self.root / "origin.git"
        self.source = self.root / "source"
        self.state = self.root / "state"
        self.competitor = self.root / "competitor"
        git(self.root, "init", "--bare", str(self.remote))
        self.source.mkdir()
        git(self.source, "init", "-b", "main")
        git(self.source, "config", "user.name", "fixture")
        git(self.source, "config", "user.email", "fixture@example.test")
        (self.source / "README.md").write_text("workflow fixture\n", encoding="utf-8")
        git(self.source, "add", "README.md")
        git(self.source, "commit", "-m", "seed")
        git(self.source, "remote", "add", "origin", str(self.remote))
        git(self.source, "push", "-u", "origin", "main")
        git(self.remote, "symbolic-ref", "HEAD", "refs/heads/main")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_state(self, command: str, *args: str, ok: bool = True) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
        result = subprocess.run(
            ["python3", str(STATE_TOOL), command, *args],
            cwd=ROOT,
            text=True,
            capture_output=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        if ok and result.returncode:
            self.fail(result.stderr or result.stdout)
        payload = json.loads(result.stdout) if result.stdout.strip().startswith("{") else {}
        return result, payload

    def prepare(self, path: pathlib.Path | None = None) -> tuple[str, dict[str, str]]:
        worktree = path or self.state
        _result, payload = self.run_state(
            "prepare", "--source-repo", str(self.source), "--worktree", str(worktree),
            "--branch", BRANCH, "--repository", REPOSITORY,
        )
        return payload["old_sha"], payload

    def push(self, worktree: pathlib.Path, old_sha: str, *, ok: bool = True) -> dict[str, str]:
        _result, payload = self.run_state(
            "commit-push", "--worktree", str(worktree), "--branch", BRANCH,
            "--repository", REPOSITORY, "--expected-old-sha", old_sha,
            "--message", "fixture state update", ok=ok,
        )
        return payload

    def test_first_bootstrap_and_archive_paths_use_only_owned_state_root(self) -> None:
        old_sha, _ = self.prepare()
        self.assertEqual(old_sha, "")
        marker = self.state / STATE_ROOT / "state-root.json"
        self.assertTrue(marker.is_file())
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["repository"], REPOSITORY)
        generation_id = "a" * 64
        generation = self.state / STATE_ROOT / "sources" / "data_go_kr" / "generations" / f"{generation_id}.json"
        generation.parent.mkdir(parents=True)
        generation.write_text('{"fixture":true}\n', encoding="utf-8")
        first = self.push(self.state, old_sha)
        self.assertEqual(first["changed"], "true")

        second_old_sha, _ = self.prepare(self.root / "state-again")
        self.assertEqual(second_old_sha, first["new_sha"])
        entries = git(self.root / "state-again", "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines()
        self.assertIn(f"{STATE_ROOT}/state-root.json", entries)
        self.assertIn(f"{STATE_ROOT}/sources/data_go_kr/generations/{generation_id}.json", entries)
        self.assertTrue(entries)
        self.assertTrue(all(path.startswith(f"{STATE_ROOT}/") for path in entries))

    def test_exact_replay_transition_uses_existing_bare_state_cas_and_readback(self) -> None:
        fixture_root = self.root / "exact-replay-fixture"
        fixture_root.mkdir()
        fixture = write_exact_replay_fixture(fixture_root)
        receipt = fixture["receipt"]
        assert isinstance(receipt, dict)
        generation_id = str(receipt["generation_id"])
        generation_rel = f"{STATE_ROOT}/sources/data_go_kr/generations/{generation_id}.json"
        index_rel = f"{STATE_ROOT}/sources/data_go_kr/index.json"
        fixture_repo = fixture_root / "state-repo"

        def fixture_json(commit: object, relative: str) -> dict[str, object]:
            return json.loads(git(fixture_repo, "show", f"{commit}:{relative}").stdout)

        old_sha, _ = self.prepare()
        self.assertEqual(old_sha, "")
        prior_checkpoint = fixture_json(fixture["old_sha"], generation_rel)
        prior_index = fixture_json(fixture["old_sha"], index_rel)
        for relative, value in ((generation_rel, prior_checkpoint), (index_rel, prior_index)):
            target = self.state / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
        seeded = self.push(self.state, old_sha)
        self.assertEqual(seeded["changed"], "true")

        replay_state = self.root / "replay-state"
        selected_sha, _ = self.prepare(replay_state)
        self.assertEqual(selected_sha, seeded["new_sha"])
        current_checkpoint = fixture_json(fixture["claim_sha"], generation_rel)
        current_index = fixture_json(fixture["claim_sha"], index_rel)
        for relative, value in ((generation_rel, current_checkpoint), (index_rel, current_index)):
            (replay_state / relative).write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
        persisted = self.push(replay_state, selected_sha)
        self.assertEqual(persisted["changed"], "true")
        self.assertNotEqual(persisted["new_sha"], selected_sha)

        readback = self.root / "replay-readback"
        readback_sha, _ = self.prepare(readback)
        self.assertEqual(readback_sha, persisted["new_sha"])
        self.assertEqual(json.loads((readback / generation_rel).read_text(encoding="utf-8")), current_checkpoint)
        self.assertEqual(json.loads((readback / index_rel).read_text(encoding="utf-8")), current_index)
        result = fixture["result"]
        assert isinstance(result, dict)
        schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text(encoding="utf-8"))
        rebuilt = PROCESSOR.build_replay_persistence_receipt(
            prior_checkpoint=prior_checkpoint,
            current_checkpoint=current_checkpoint,
            prior_index=prior_index,
            current_index=current_index,
            result=result,
            state_head_sha=selected_sha,
            checkpoint_schema=schema,
        )
        self.assertEqual(
            rebuilt["state_changes"],
            sorted([
                f"sources/data_go_kr/generations/{generation_id}.json#/checkpoint_sha256",
                f"sources/data_go_kr/generations/{generation_id}.json#/last_heartbeat_at",
                f"sources/data_go_kr/index.json#/generations/{generation_id}/updated_at",
            ]),
        )
        changed_paths = git(readback, "diff-tree", "--no-commit-id", "--name-only", "-r", readback_sha).stdout.splitlines()
        self.assertEqual(sorted(changed_paths), sorted([generation_rel, index_rel]))

    def test_remote_change_after_checkout_fails_compare_and_swap(self) -> None:
        old_sha, _ = self.prepare()
        self.push(self.state, old_sha)
        stale_sha, _ = self.prepare(self.root / "stale")
        stale_file = self.root / "stale" / STATE_ROOT / "quarantine" / f"{'b' * 64}.json"
        stale_file.parent.mkdir(parents=True)
        stale_file.write_text('{"stale":true}\n', encoding="utf-8")

        git(self.root, "clone", str(self.remote), str(self.competitor))
        git(self.competitor, "checkout", "--track", "-b", BRANCH, f"origin/{BRANCH}")
        git(self.competitor, "config", "user.name", "fixture")
        git(self.competitor, "config", "user.email", "fixture@example.test")
        winner = self.competitor / STATE_ROOT / "quarantine" / f"{'c' * 64}.json"
        winner.parent.mkdir(parents=True)
        winner.write_text('{"winner":true}\n', encoding="utf-8")
        git(self.competitor, "add", STATE_ROOT)
        git(self.competitor, "commit", "-m", "concurrent state update")
        git(self.competitor, "push", "origin", f"HEAD:refs/heads/{BRANCH}")
        winner_sha = git(self.competitor, "rev-parse", "HEAD").stdout.strip()

        result, _ = self.run_state(
            "commit-push", "--worktree", str(self.root / "stale"), "--branch", BRANCH,
            "--repository", REPOSITORY, "--expected-old-sha", stale_sha,
            "--message", "stale update", ok=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("compare_and_swap_conflict", result.stderr)
        self.assertEqual(git(self.competitor, "ls-remote", "origin", f"refs/heads/{BRANCH}").stdout.split()[0], winner_sha)
        self.assertFalse((self.competitor / STATE_ROOT / "quarantine" / f"{'b' * 64}.json").exists())

    def test_out_of_root_edit_is_preserved_and_never_pushed(self) -> None:
        old_sha, _ = self.prepare()
        self.push(self.state, old_sha)
        previous_remote = git(self.source, "ls-remote", "origin", f"refs/heads/{BRANCH}").stdout.split()[0]
        human_edit = self.state / "README.md"
        human_edit.write_text("human edit\n", encoding="utf-8")
        result, _ = self.run_state(
            "commit-push", "--worktree", str(self.state), "--branch", BRANCH,
            "--repository", REPOSITORY, "--expected-old-sha", previous_remote,
            ok=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside_owned_root", result.stderr)
        self.assertEqual(human_edit.read_text(encoding="utf-8"), "human edit\n")
        self.assertEqual(git(self.source, "ls-remote", "origin", f"refs/heads/{BRANCH}").stdout.split()[0], previous_remote)

    def test_force_with_lease_rejects_a_change_during_the_push(self) -> None:
        old_sha, _ = self.prepare()
        self.push(self.state, old_sha)
        stale_sha, _ = self.prepare(self.root / "stale-push")
        stale_file = self.root / "stale-push" / STATE_ROOT / "quarantine" / f"{'d' * 64}.json"
        stale_file.parent.mkdir(parents=True)
        stale_file.write_text('{"stale":true}\n', encoding="utf-8")

        git(self.root, "clone", str(self.remote), str(self.competitor))
        git(self.competitor, "checkout", "--track", "-b", BRANCH, f"origin/{BRANCH}")
        git(self.competitor, "config", "user.name", "fixture")
        git(self.competitor, "config", "user.email", "fixture@example.test")
        winner = self.competitor / STATE_ROOT / "quarantine" / f"{'e' * 64}.json"
        winner.parent.mkdir(parents=True)
        winner.write_text('{"winner":true}\n', encoding="utf-8")
        git(self.competitor, "add", STATE_ROOT)
        git(self.competitor, "commit", "-m", "concurrent winner")
        winner_sha = git(self.competitor, "rev-parse", "HEAD").stdout.strip()

        hook_dir = pathlib.Path(git(self.root / "stale-push", "rev-parse", "--git-path", "hooks").stdout.strip())
        if not hook_dir.is_absolute():
            hook_dir = self.root / "stale-push" / hook_dir
        hook_dir.mkdir(parents=True, exist_ok=True)
        hook = hook_dir / "pre-push"
        hook.write_text(
            "#!/bin/sh\n"
            "unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_PREFIX\n"
            f"git -C {shlex.quote(str(self.competitor))} push origin HEAD:refs/heads/{BRANCH}\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)

        result, _ = self.run_state(
            "commit-push", "--worktree", str(self.root / "stale-push"), "--branch", BRANCH,
            "--repository", REPOSITORY, "--expected-old-sha", stale_sha,
            "--message", "stale push", ok=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("git_push_failed", result.stderr)
        remote_sha = git(self.competitor, "ls-remote", "origin", f"refs/heads/{BRANCH}").stdout.split()[0]
        self.assertEqual(remote_sha, winner_sha)
        self.assertFalse((self.competitor / STATE_ROOT / "quarantine" / f"{'d' * 64}.json").exists())


class WorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def test_process_install_declares_yaml_and_real_derivation_cli_reaches_durable_index_guard(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        install_position = next(
            index for index, step in enumerate(steps)
            if step.get("name") == "Materialize canonical registry and install validators"
        )
        derivation_position = next(
            index for index, step in enumerate(steps) if step.get("id") == "derivation"
        )
        install = steps[install_position]
        self.assertEqual(install["if"], "steps.select.outputs.decision == 'process'")
        self.assertIn("'jsonschema==4.25.1' 'PyYAML==6.0.2'", install["run"])
        self.assertLess(install_position, derivation_position)

        with tempfile.TemporaryDirectory(prefix="catalogue-derivation-bootstrap-") as temp:
            root = pathlib.Path(temp)
            state_dir = root / "state"
            index_path = state_dir / "sources/data_go_kr/index.json"
            index_path.parent.mkdir(parents=True)
            index_bytes = json.dumps({
                "schema_version": "datapan.upstream-catalogue-checkpoint.v1",
                "generations": [],
                "detail_queue_cursor": 0,
                "detail_retry_state": {},
            }, sort_keys=True).encode("utf-8") + b"\n"
            index_path.write_bytes(index_bytes)
            output_dir = root / "derivation-output"
            github_output = root / "github-output"
            unavailable_path = root / "not-read-before-index-selection"
            env = {
                **os.environ,
                "PATH": str(root / "empty-bin"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            env.pop("GH_TOKEN", None)
            env.pop("GITHUB_TOKEN", None)
            command = [
                sys.executable,
                str(ROOT / "scripts/prepare-upstream-catalogue-derivation.py"),
                "--main-root", str(ROOT),
                "--source-root", str(ROOT),
                "--state-dir", str(state_dir),
                "--target-generation-id", "a" * 64,
                "--repository", REPOSITORY,
                "--default-branch", "main",
                "--collector-admission", str(unavailable_path / "admission.json"),
                "--candidate", str(unavailable_path / "candidate.json"),
                "--refresh-evidence", str(unavailable_path / "refresh.json"),
                "--diff", str(unavailable_path / "diff.json"),
                "--resume-bundle", str(unavailable_path / "resume-bundle"),
                "--output-dir", str(output_dir),
                "--github-output", str(github_output),
            ]
            result = subprocess.run(
                command, cwd=ROOT, env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(json.loads(result.stderr), {
                "eligible": False,
                "reason": "selected_generation_not_durable",
            })
            self.assertEqual(index_path.read_bytes(), index_bytes)
            self.assertFalse(output_dir.exists())
            self.assertFalse(github_output.exists())
            self.assertFalse(unavailable_path.exists())

    def test_new_observation_without_selected_parent_returns_without_reading_admission_inputs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="catalogue-new-observation-preparation-") as temp:
            root = pathlib.Path(temp)
            state_dir = root / "state"
            index_path = state_dir / "sources/data_go_kr/index.json"
            index_path.parent.mkdir(parents=True)
            index_bytes = json.dumps({
                "schema_version": "datapan.upstream-catalogue-checkpoint.v1",
                "generations": [], "detail_queue_cursor": 0, "detail_retry_state": {},
            }, sort_keys=True).encode("utf-8") + b"\n"
            index_path.write_bytes(index_bytes)
            output_dir = root / "output"
            github_output = root / "github-output"
            unavailable = root / "must-not-be-read"
            command = [
                sys.executable,
                str(ROOT / "scripts/prepare-upstream-catalogue-derivation.py"),
                "--main-root", str(unavailable / "main"),
                "--source-root", str(unavailable / "source"),
                "--state-dir", str(state_dir),
                "--repository", REPOSITORY, "--default-branch", "main",
                "--collector-admission", str(unavailable / "admission.json"),
                "--candidate", str(unavailable / "candidate.json"),
                "--refresh-evidence", str(unavailable / "evidence.json"),
                "--diff", str(unavailable / "diff.json"),
                "--resume-bundle", str(unavailable / "bundle"),
                "--output-dir", str(output_dir), "--github-output", str(github_output),
            ]
            result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                "eligible": False,
                "reason": "new_observation_no_existing_processor_parent",
            })
            self.assertIn("derivation_enabled=false", github_output.read_text(encoding="utf-8"))
            self.assertEqual(index_path.read_bytes(), index_bytes)
            self.assertFalse(unavailable.exists())

    def test_triggers_and_trusted_run_gates_are_explicit(self) -> None:
        triggers = self.workflow["on"]
        self.assertEqual(triggers["workflow_run"]["workflows"], ["Upstream catalog refresh"])
        self.assertEqual(triggers["workflow_run"]["types"], ["completed"])
        self.assertEqual(triggers["schedule"][0]["cron"], "17 * * * *")
        self.assertIn("workflow_dispatch", triggers)
        dispatch = triggers["workflow_dispatch"].get("inputs", {})
        self.assertEqual(dispatch.get("producer_run_id", {}).get("required"), "false")
        job_if = self.workflow["jobs"]["process"]["if"]
        self.assertIn("workflow_run.conclusion == 'success'", job_if)
        self.assertIn("workflow_run.head_repository.full_name == github.repository", job_if)
        self.assertIn("workflow_run.head_branch == github.event.repository.default_branch", job_if)
        self.assertIn("github.ref == format('refs/heads/{0}', github.event.repository.default_branch)", job_if)
        self.assertIn('"path": ".github/workflows/upstream-catalog-refresh.yml"', self.text)
        dispatch = triggers["workflow_dispatch"].get("inputs", {})
        self.assertEqual(dispatch.get("recover_failed_processor_run_id", {}).get("required"), "false")

    def test_durable_reservation_and_output_artifact_contract_are_wired(self) -> None:
        self.assertIn("automation/upstream-catalogue-state", self.text)
        self.assertIn("--claim-only", self.text)
        self.assertIn("--require-durable-reservation", self.text)
        self.assertIn("--processor-run-id", self.text)
        self.assertIn("--processor-artifact-run-id", self.text)
        self.assertIn("--bind-output-artifact-id", self.text)
        self.assertIn("upstream-catalogue-processing-${{ github.run_id }}-${{ github.run_attempt }}", self.text)
        self.assertIn("retention-days: 30", self.text)
        self.assertIn("processing_artifact_id", self.text)
        self.assertIn("processing_status", self.text)

    def test_scheduled_handoff_uses_authenticated_bounded_discovery_before_selection(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        handoff = next(step for step in steps if step.get("id") == "handoff")
        selector = next(step for step in steps if step.get("id") == "select")
        producer_attempt = next(step for step in steps if step.get("id") == "producer_attempt")
        artifact = next(step for step in steps if step.get("id") == "input_artifact")
        self.assertEqual(handoff["if"], (
            "github.event_name == 'schedule' || "
            "(github.event_name == 'workflow_dispatch' &&\n"
            " github.ref == format('refs/heads/{0}', github.event.repository.default_branch) &&\n"
            " inputs.producer_run_id == '' && inputs.recover_failed_processor_run_id == '')"
        ))
        self.assertEqual(handoff["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertIn("--state-dir", handoff["run"])
        self.assertIn("--reserve-api-requests 3", producer_attempt["run"])
        self.assertLess(steps.index(handoff), steps.index(selector))
        self.assertLess(steps.index(selector), steps.index(producer_attempt))
        self.assertLess(steps.index(producer_attempt), steps.index(artifact))

    def test_state_compare_and_swap_precedes_the_live_detail_worker(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        ids = [step.get("id", "") for step in steps]
        claim_position = ids.index("claim")
        push_position = ids.index("claim_push")
        worker_position = ids.index("run_processor")
        self.assertLess(claim_position, push_position)
        self.assertLess(push_position, worker_position)
        claim = steps[claim_position]["run"]
        push = steps[push_position]["run"]
        worker = steps[worker_position]["run"]
        self.assertIn("--claim-only", claim)
        self.assertIn("--expected-old-sha", push)
        self.assertIn("steps.claim.outputs.checkpoint_persisted == 'true'", steps[push_position]["if"])
        self.assertIn("steps.claim.outputs.exit_code != '1'", steps[push_position]["if"])
        self.assertIn('print(f"replay_candidate=', claim)
        self.assertIn('print(f"replay_authenticated=', claim)
        self.assertIn("steps.claim.outputs.replay_authenticated == 'true'", steps[push_position]["if"])
        self.assertIn("upstream-catalogue-replay-persistence-receipt.json", claim)
        self.assertIn("steps.claim_push.outputs.claim_sha", steps[worker_position]["if"])
        self.assertIn("steps.claim.outputs.replay_candidate != 'true'", steps[worker_position]["if"])
        self.assertIn("--require-durable-reservation", worker)
        self.assertIn("python3 ../bootstrap/scripts/process-upstream-catalogue-candidate.py", worker)

    def test_failed_same_observation_parent_authentication_cannot_fall_back_to_legacy_claim(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        derivation_position = next(
            index for index, step in enumerate(steps) if step.get("id") == "derivation"
        )
        claim_position = next(index for index, step in enumerate(steps) if step.get("id") == "claim")
        derivation = steps[derivation_position]
        claim = steps[claim_position]
        self.assertLess(derivation_position, claim_position)
        self.assertIn("steps.derivation.outcome != 'failure'", claim["if"])
        # A failed strict intake (for example, an unavailable journal or a
        # same-A canonical row that no longer matches) must prevent the
        # legacy claim step from manufacturing a different generation ID.
        self.assertIn("--claim-only", claim["run"])
        self.assertEqual(claim["env"]["TARGET_GENERATION_ID"], "${{ steps.select.outputs.generation_id }}")
        self.assertEqual(derivation["id"], "derivation")
        self.assertEqual(
            derivation["env"]["PRODUCER_RUN_ATTEMPT"],
            "${{ steps.producer_attempt.outputs.run_attempt }}",
        )
        self.assertEqual(
            derivation["env"]["ARTIFACT_DIGEST"],
            "${{ steps.producer_attempt.outputs.artifact_digest_sha256 }}",
        )
        self.assertIn("--collector-archive", derivation["run"])
        self.assertIn("--producer-observe-job-started-at", derivation["run"])
        self.assertIn("--producer-artifact-size-bytes", derivation["run"])
        selected_attempt_metadata = {
            "PRODUCER_RUN_ATTEMPT": ("run_attempt", "--producer-run-attempt"),
            "PRODUCER_RUN_STARTED_AT": ("run_started_at", "--producer-run-started-at"),
            "PRODUCER_RUN_COMPLETED_AT": ("run_completed_at", "--producer-run-completed-at"),
            "OBSERVE_JOB_STARTED_AT": ("observe_job_started_at", "--producer-observe-job-started-at"),
            "OBSERVE_JOB_COMPLETED_AT": ("observe_job_completed_at", "--producer-observe-job-completed-at"),
            "ARTIFACT_CREATED_AT": ("artifact_created_at", "--producer-artifact-created-at"),
            "ARTIFACT_DIGEST": ("artifact_digest_sha256", "--producer-artifact-digest-sha256"),
            "ARTIFACT_SIZE": ("artifact_size_bytes", "--producer-artifact-size-bytes"),
            "PRODUCER_EVENT": ("event", "--producer-event"),
        }
        for step_id in ("claim", "run_processor"):
            consumer = next(step for step in steps if step.get("id") == step_id)
            for env_name, (output_name, cli_flag) in selected_attempt_metadata.items():
                self.assertEqual(
                    consumer["env"][env_name],
                    "${{ steps.producer_attempt.outputs." + output_name + " }}",
                )
                self.assertIn(cli_flag, consumer["run"])

    def test_trusted_bootstrap_code_uses_exact_producer_worktree_inputs(self) -> None:
        job = self.workflow["jobs"]["process"]
        steps = job["steps"]
        by_id = {step.get("id"): step for step in steps if step.get("id")}
        checkout = next(step for step in steps if step.get("name") == "Checkout workflow source")
        self.assertEqual(checkout["with"]["path"], "bootstrap")
        producer = by_id["producer"]["run"]
        self.assertIn('git worktree add --detach ../datapan-registry "${source_sha}"', producer)
        materialize = next(step for step in steps if step.get("name") == "Materialize canonical registry and install validators")["run"]
        self.assertIn("python3 ../bootstrap/scripts/materialize-canonical-registry.py", materialize)
        self.assertIn("python3 ../bootstrap/scripts/validate-source-refresh-policy.py", materialize)
        self.assertIn("--schema ../bootstrap/schemas/datapan.source-refresh-policy.v1.schema.json", materialize)

        processor_path = "../bootstrap/scripts/process-upstream-catalogue-candidate.py"
        composer_path = "../bootstrap/scripts/compose-upstream-catalogue-candidate.py"
        checkpoint_path = "../bootstrap/schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json"
        for step_id in ("claim", "run_processor"):
            run = by_id[step_id]["run"]
            self.assertIn(f"python3 {processor_path}", run)
            self.assertIn(f"--composer {composer_path}", run)
            self.assertIn(f"--checkpoint-schema {checkpoint_path}", run)
            self.assertNotIn("python3 scripts/process-upstream-catalogue-candidate.py", run)
        bind = by_id["bind_push"]["run"]
        self.assertIn(f"python3 {processor_path}", bind)
        self.assertIn(f"--checkpoint-schema {checkpoint_path}", bind)

        self.assertEqual(job["outputs"]["producer_head_sha"], "${{ steps.producer.outputs.head_sha }}")
        self.assertEqual(job["outputs"]["processor_head_sha"], "${{ steps.processor_revision.outputs.head_sha }}")
        revision_step = by_id["processor_revision"]
        self.assertIn("git rev-parse HEAD", revision_step["run"])
        summary = by_id["publish_result"]
        self.assertEqual(summary["env"]["PRODUCER_HEAD_SHA"], "${{ steps.producer.outputs.head_sha }}")
        self.assertEqual(summary["env"]["PROCESSOR_HEAD_SHA"], "${{ steps.processor_revision.outputs.head_sha }}")
        for identity in ("baseline_sha256", "policy_sha256", "adapter_revision", "generator_revision", "extractor_revision"):
            self.assertIn(identity, summary["run"])

    def test_ready_is_bundle_verified_and_artifact_locator_is_bound_before_success(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        by_id = {step.get("id"): step for step in steps if step.get("id")}
        bundle = by_id["bundle_check"]["run"]
        bind = by_id["bind_push"]
        self.assertIn('composition_status in {"ready", "ready_scoped"}', bundle)
        self.assertIn('entry_paths == ready_bundle_paths', bundle)
        self.assertIn('"upstream-catalogue-processing-result.json"', bundle)
        self.assertIn("steps.bundle_check.outputs.verified == 'true'", bind["if"])
        self.assertIn("--bind-output-artifact-id", bind["run"])
        self.assertIn("--bind-output-artifact-expires-at", bind["run"])
        self.assertIn("--bind-generation-id", bind["run"])
        self.assertIn("steps.bundle_check.outputs.generation_id != ''", bind["if"])
        self.assertIn("steps.bundle_check.outputs.replay != 'true'", bind["if"])
        final_gate = next(step for step in steps if step.get("name", "").startswith("Fail non-ready"))
        self.assertIn("state_publication_status", final_gate["if"])

    def test_failed_processor_recovery_is_exact_authenticated_result_only_cas(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        by_id = {step.get("id"): step for step in steps if step.get("id")}
        select = by_id["select"]["run"]
        self.assertIn("recover_failed_processor_run_id are mutually exclusive", select)
        self.assertIn("decision=recover", select)
        self.assertIn("expected_checkpoint_sha256", select)
        artifact = by_id["failed_artifact"]
        self.assertEqual(artifact["if"], "steps.select.outputs.decision == 'recover'")
        self.assertIn('run.get("conclusion")', artifact["run"])
        self.assertIn("sha256:", artifact["run"])
        self.assertIn("actions/artifacts/${artifact_id}/zip", artifact["run"])
        self.assertIn("downloaded failed processor artifact digest mismatch", artifact["run"])
        recovery = by_id["run_recovery"]
        self.assertEqual(recovery["if"], "steps.select.outputs.decision == 'recover'")
        self.assertIn("--recover-failed-processor-run-id", recovery["run"])
        self.assertIn("--expected-checkpoint-sha256", recovery["run"])
        self.assertIn("--expected-state-head-sha", recovery["run"])
        self.assertNotIn("--candidate", recovery["run"])
        bind = by_id["bind_recovery"]
        self.assertIn("steps.bundle_check.outputs.verified == 'true'", bind["if"])
        self.assertIn("--expected-old-sha", bind["run"])
        self.assertIn('${{ steps.state.outputs.old_sha }}', bind["env"]["EXPECTED_STATE_HEAD_SHA"])
        self.assertIn('--expected-old-sha "${EXPECTED_STATE_HEAD_SHA}"', bind["run"])
        self.assertIn("steps.bind_recovery.outputs.published", by_id["publish_result"]["run"])

    def test_exact_terminal_replay_is_a_verified_no_candidate_noop(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        claim_step = next(step for step in steps if step.get("id") == "claim")
        bundle_step = next(step for step in steps if step.get("id") == "bundle_check")
        ensure_step = next(step for step in steps if step.get("name", "").startswith("Ensure the processor artifact"))
        bind = next(step for step in steps if step.get("id") == "bind_push")
        publish = next(step for step in steps if step.get("id") == "publish_result")
        self.assertIn("processing_replay:", self.text)
        self.assertIn("candidate_available:", self.text)
        replay_receipt_lines = [
            line for line in publish["run"].splitlines()
            if line.lstrip().startswith("elif ") and "steps.bundle_check.outputs.replay" in line
        ]
        self.assertEqual(len(replay_receipt_lines), 2)
        self.assertTrue(all('${{ steps.claim_push.outcome }}" = "success"' in line for line in replay_receipt_lines))
        with tempfile.TemporaryDirectory(prefix="catalogue-terminal-replay-") as temp:
            repo = pathlib.Path(temp)
            fixture = write_exact_replay_fixture(repo)
            result_path = pathlib.Path(fixture["output_root"]) / "upstream-catalogue-processing-result.json"
            state_repo = repo / "state-repo"
            generation_id = str(fixture["receipt"]["generation_id"])
            state_paths = (
                f"{STATE_ROOT}/sources/data_go_kr/generations/{generation_id}.json",
                f"{STATE_ROOT}/sources/data_go_kr/index.json",
            )
            pending_state = {
                relative: git(state_repo, "show", f"{fixture['claim_sha']}:{relative}").stdout
                for relative in state_paths
            }
            git(state_repo, "reset", "--hard", str(fixture["old_sha"]))
            for relative, value in pending_state.items():
                (state_repo / relative).write_text(value, encoding="utf-8")
            marker = 'python3 - <<\'PY\' >> "${GITHUB_OUTPUT}"\n'
            embedded = claim_step["run"].split(marker, 1)[1].split("\nPY\n", 1)[0]
            claim_output = repo / "claim-output"
            claim_check = subprocess.run(
                [sys.executable, "-c", embedded], cwd=repo / "datapan-registry",
                env={
                    **os.environ,
                    "PROCESS_EXIT_CODE": "0",
                    "EXPECTED_STATE_HEAD_SHA": str(fixture["old_sha"]),
                    "GITHUB_OUTPUT": str(claim_output),
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                text=True, capture_output=True,
            )
            self.assertEqual(claim_check.returncode, 0, claim_check.stderr or claim_check.stdout)
            claim_outputs = dict(
                line.split("=", 1) for line in claim_check.stdout.splitlines()
            )
            self.assertEqual(claim_outputs, {
                "checkpoint_persisted": "true",
                "replay_candidate": "true",
                "replay_authenticated": "true",
            })
            unexpected_state = state_repo / STATE_ROOT / "unexpected-replay-state.json"
            unexpected_state.write_text('{"unexpected":true}\n', encoding="utf-8")
            unexpected_claim_state = subprocess.run(
                [sys.executable, "-c", embedded], cwd=repo / "datapan-registry",
                env={
                    **os.environ,
                    "PROCESS_EXIT_CODE": "0",
                    "EXPECTED_STATE_HEAD_SHA": str(fixture["old_sha"]),
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                text=True, capture_output=True,
            )
            self.assertEqual(unexpected_claim_state.returncode, 0)
            self.assertEqual(
                dict(line.split("=", 1) for line in unexpected_claim_state.stdout.splitlines()),
                {
                    "checkpoint_persisted": "false",
                    "replay_candidate": "true",
                    "replay_authenticated": "false",
                },
            )
            unexpected_state.unlink()
            claim_receipt = pathlib.Path(fixture["output_root"]) / PROCESSOR.REPLAY_PERSISTENCE_RECEIPT
            claim_receipt_bytes = claim_receipt.read_bytes()
            claim_receipt.unlink()
            missing_claim_receipt = subprocess.run(
                [sys.executable, "-c", embedded], cwd=repo / "datapan-registry",
                env={
                    **os.environ,
                    "PROCESS_EXIT_CODE": "0",
                    "EXPECTED_STATE_HEAD_SHA": str(fixture["old_sha"]),
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                text=True, capture_output=True,
            )
            self.assertEqual(missing_claim_receipt.returncode, 0)
            self.assertEqual(
                dict(line.split("=", 1) for line in missing_claim_receipt.stdout.splitlines()),
                {
                    "checkpoint_persisted": "false",
                    "replay_candidate": "true",
                    "replay_authenticated": "false",
                },
            )
            claim_receipt.write_bytes(claim_receipt_bytes)
            git(state_repo, "reset", "--hard", str(fixture["claim_sha"]))

            def check_bundle(label: str, **overrides: str) -> dict[str, str]:
                result_path.write_text(
                    json.dumps(fixture["result"], sort_keys=True) + "\n", encoding="utf-8",
                )
                output = repo / f"bundle-output-{label}"
                env = {
                    **os.environ,
                    "DECISION": "process",
                    "PROCESSOR_RUN_ID": str(fixture["processor_run_id"]),
                    "PROCESSOR_ARTIFACT_RUN_ID": str(fixture["processor_artifact_run_id"]),
                    "PRODUCER_RUN_ID": str(fixture["producer_run_id"]),
                    "REPOSITORY": REPOSITORY,
                    "STATE_HEAD_SHA": str(fixture["old_sha"]),
                    "CLAIM_SHA": str(fixture["claim_sha"]),
                    "CLAIM_CHANGED": "true",
                    "CLAIM_OUTCOME": "success",
                    "GITHUB_OUTPUT": str(output),
                    **overrides,
                }
                bundle = subprocess.run(
                    ["bash", "-c", bundle_step["run"]], cwd=repo, env=env,
                    text=True, capture_output=True,
                )
                self.assertEqual(bundle.returncode, 0, bundle.stderr or bundle.stdout)
                return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())

            outputs = check_bundle("valid")
            self.assertEqual(outputs["verified"], "true")
            self.assertEqual(outputs["replay"], "true")
            self.assertEqual(outputs["candidate_available"], "false")
            self.assertEqual(outputs["status"], "idle")
            self.assertEqual(outputs["generation_id"], "")

            unexpected_committed_state = state_repo / STATE_ROOT / "unexpected-replay-state.json"
            unexpected_committed_state.write_text('{"unexpected":true}\n', encoding="utf-8")
            git(state_repo, "add", str(unexpected_committed_state.relative_to(state_repo)))
            git(state_repo, "commit", "-m", "unexpected replay state")
            unexpected_claim_sha = git(state_repo, "rev-parse", "HEAD").stdout.strip()
            unexpected_commit = check_bundle("unexpected-state-path", CLAIM_SHA=unexpected_claim_sha)
            self.assertEqual(unexpected_commit["verified"], "false")
            self.assertEqual(unexpected_commit["replay"], "false")
            git(state_repo, "reset", "--hard", str(fixture["claim_sha"]))

            for label, overrides in (
                ("wrong-old-state", {"STATE_HEAD_SHA": "f" * 40}),
                ("claim-failed", {"CLAIM_OUTCOME": "failure"}),
                ("changed-mismatch", {"CLAIM_CHANGED": "false"}),
                ("wrong-a-run", {"PRODUCER_RUN_ID": "37548691739"}),
                ("wrong-b-run", {"PROCESSOR_RUN_ID": "778-1"}),
            ):
                rejected = check_bundle(label, **overrides)
                self.assertEqual(rejected["verified"], "false", label)
                self.assertEqual(rejected["replay"], "false", label)

            receipt_path = pathlib.Path(fixture["output_root"]) / PROCESSOR.REPLAY_PERSISTENCE_RECEIPT
            original_receipt = receipt_path.read_bytes()
            receipt_path.unlink()
            missing = check_bundle("missing-receipt")
            self.assertEqual(missing["verified"], "false")
            self.assertEqual(missing["replay"], "false")
            receipt_path.write_bytes(original_receipt)

            wrong_generation = json.loads(original_receipt)
            wrong_generation["generation_id"] = "e" * 64
            unsigned_wrong_generation = dict(wrong_generation)
            unsigned_wrong_generation.pop("receipt_sha256")
            wrong_generation["receipt_sha256"] = PROCESSOR._object_sha256(unsigned_wrong_generation)
            receipt_path.write_text(json.dumps(wrong_generation, sort_keys=True) + "\n", encoding="utf-8")
            rejected = check_bundle("wrong-generation")
            self.assertEqual(rejected["verified"], "false")
            self.assertEqual(rejected["replay"], "false")
            receipt_path.write_bytes(original_receipt)

            forged = json.loads(original_receipt)
            forged["processor_artifact_run_id"] = "778"
            receipt_path.write_text(json.dumps(forged, sort_keys=True) + "\n", encoding="utf-8")
            rejected = check_bundle("forged-receipt")
            self.assertEqual(rejected["verified"], "false")
            self.assertEqual(rejected["replay"], "false")
            receipt_path.write_bytes(original_receipt)
            result_path.write_text(
                json.dumps(fixture["result"], sort_keys=True) + "\n", encoding="utf-8",
            )

            ensure = subprocess.run(
                ["bash", "-c", ensure_step["run"]], cwd=repo,
                env={**os.environ, "BUNDLE_CHECK_OUTCOME": "success", "BUNDLE_CHECK_VERIFIED": "true"},
                text=True, capture_output=True,
            )
            self.assertEqual(ensure.returncode, 0, ensure.stderr or ensure.stdout)
            self.assertEqual(json.loads(result_path.read_text(encoding="utf-8")), fixture["result"])
            self.assertIn("steps.bundle_check.outputs.replay != 'true'", bind["if"])

    def test_older_admitted_v2_replay_is_bound_at_claim_and_bundle_cas(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        claim_step = next(step for step in steps if step.get("id") == "claim")
        bundle_step = next(step for step in steps if step.get("id") == "bundle_check")
        state_fixture = StateBranchWorkflowFixture(
            "test_first_bootstrap_and_archive_paths_use_only_owned_state_root",
        )
        state_fixture.setUp()
        self.addCleanup(state_fixture.tearDown)
        with tempfile.TemporaryDirectory(prefix="catalogue-older-v2-workflow-") as temp:
            repo = pathlib.Path(temp)
            fixture = write_exact_replay_fixture(repo, older_admitted=True)
            state_repo = repo / "state-repo"
            old_sha = str(fixture["old_sha"])
            generation_id = str(fixture["receipt"]["generation_id"])
            checkpoint_rel = f"{STATE_ROOT}/sources/data_go_kr/generations/{generation_id}.json"
            index_rel = f"{STATE_ROOT}/sources/data_go_kr/index.json"

            def committed_json(commit: str, relative: str) -> dict[str, object]:
                return json.loads(git(state_repo, "show", f"{commit}:{relative}").stdout)

            git(state_repo, "reset", "--hard", old_sha)
            current_checkpoint = committed_json(str(fixture["claim_sha"]), checkpoint_rel)
            current_index = committed_json(str(fixture["claim_sha"]), index_rel)
            target_id = str(fixture["receipt"]["generation_id"])
            target_rows = [row for row in current_index["generations"] if row["generation_id"] == target_id]
            self.assertEqual(len(target_rows), 1)
            current_ids = [row["generation_id"] for row in current_index["generations"]]
            self.assertGreater(len(current_ids), 1)
            reordered_index = copy.deepcopy(current_index)
            reordered_index["generations"] = [
                row for row in reordered_index["generations"] if row["generation_id"] != target_id
            ] + [copy.deepcopy(target_rows[0])]
            self.assertNotEqual(reordered_index["generations"], current_index["generations"])
            self.assertCountEqual(
                [row["generation_id"] for row in reordered_index["generations"]],
                current_ids,
            )
            expected_delivery = fixture["expected_delivery"]
            assert isinstance(expected_delivery, dict)

            def write_pending(index_value: dict[str, object]) -> None:
                (state_repo / checkpoint_rel).write_text(
                    json.dumps(current_checkpoint, sort_keys=True) + "\n", encoding="utf-8",
                )
                (state_repo / index_rel).write_text(
                    json.dumps(index_value, sort_keys=True) + "\n", encoding="utf-8",
                )

            git(state_repo, "remote", "add", "origin", str(state_fixture.remote))
            git(state_repo, "push", "-u", "origin", BRANCH)
            marker = 'python3 - <<\'PY\' >> "${GITHUB_OUTPUT}"\n'
            embedded_claim = claim_step["run"].split(marker, 1)[1].split("\nPY\n", 1)[0]

            def run_claim(label: str, *, index_value: dict[str, object], **override: str) -> dict[str, str]:
                write_pending(index_value)
                output = repo / f"claim-output-{label}"
                env = {
                    **os.environ,
                    "PROCESS_EXIT_CODE": "0",
                    "EXPECTED_STATE_HEAD_SHA": old_sha,
                    "PRODUCER_RUN_ID": str(expected_delivery["producer_run_id"]),
                    "V2_DELIVERY_RUN_ID": str(expected_delivery["producer_run_id"]),
                    "V2_DELIVERY_RUN_ATTEMPT": str(expected_delivery["run_attempt"]),
                    "V2_DELIVERY_ARTIFACT_ID": str(expected_delivery["artifact_id"]),
                    "V2_DELIVERY_HEAD_SHA": str(expected_delivery["head_sha"]),
                    "V2_DELIVERY_ARTIFACT_DIGEST": str(expected_delivery["artifact_digest_sha256"]),
                    "GITHUB_OUTPUT": str(output),
                    "PYTHONDONTWRITEBYTECODE": "1",
                    **override,
                }
                completed = subprocess.run(
                    [sys.executable, "-c", embedded_claim], cwd=repo / "datapan-registry",
                    env=env, text=True, capture_output=True,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
                return dict(line.split("=", 1) for line in completed.stdout.splitlines())

            self.assertEqual(
                run_claim("reordered-index", index_value=reordered_index)["replay_authenticated"],
                "false",
            )
            selector_tampering = {
                "run": {"V2_DELIVERY_RUN_ID": str(fixture["latest_producer_run_id"])},
                "attempt": {"V2_DELIVERY_RUN_ATTEMPT": str(int(expected_delivery["run_attempt"]) + 1)},
                "artifact": {"V2_DELIVERY_ARTIFACT_ID": str(int(expected_delivery["artifact_id"]) + 1)},
                "head": {"V2_DELIVERY_HEAD_SHA": "6" * 40},
                "digest": {"V2_DELIVERY_ARTIFACT_DIGEST": "d" * 64},
            }
            for field, override in selector_tampering.items():
                with self.subTest(claim_delivery_field=field):
                    self.assertEqual(
                        run_claim(field, index_value=current_index, **override)["replay_authenticated"],
                        "false",
                    )
            positive_claim = run_claim("valid", index_value=current_index)
            self.assertEqual(positive_claim, {
                "checkpoint_persisted": "true",
                "replay_candidate": "true",
                "replay_authenticated": "true",
            })

            pushed = state_fixture.push(state_repo, old_sha)
            self.assertEqual(pushed["changed"], "true")
            claim_sha = pushed["new_sha"]
            readback = state_fixture.root / "older-v2-readback"
            readback_sha, _ = state_fixture.prepare(readback)
            self.assertEqual(readback_sha, claim_sha)
            self.assertEqual(
                json.loads((readback / index_rel).read_text(encoding="utf-8")), current_index,
            )

            result_path = pathlib.Path(fixture["output_root"]) / "upstream-catalogue-processing-result.json"

            def run_bundle(label: str, *, selected_claim_sha: str, **override: str) -> dict[str, str]:
                result_path.write_text(
                    json.dumps(fixture["result"], sort_keys=True) + "\n", encoding="utf-8",
                )
                output = repo / f"bundle-output-{label}"
                env = {
                    **os.environ,
                    "DECISION": "process",
                    "PROCESSOR_RUN_ID": str(fixture["processor_run_id"]),
                    "PROCESSOR_ARTIFACT_RUN_ID": str(fixture["processor_artifact_run_id"]),
                    "PRODUCER_RUN_ID": str(expected_delivery["producer_run_id"]),
                    "REPOSITORY": REPOSITORY,
                    "STATE_HEAD_SHA": old_sha,
                    "CLAIM_SHA": selected_claim_sha,
                    "CLAIM_CHANGED": "true",
                    "CLAIM_OUTCOME": "success",
                    "V2_DELIVERY_RUN_ID": str(expected_delivery["producer_run_id"]),
                    "V2_DELIVERY_RUN_ATTEMPT": str(expected_delivery["run_attempt"]),
                    "V2_DELIVERY_ARTIFACT_ID": str(expected_delivery["artifact_id"]),
                    "V2_DELIVERY_HEAD_SHA": str(expected_delivery["head_sha"]),
                    "V2_DELIVERY_ARTIFACT_DIGEST": str(expected_delivery["artifact_digest_sha256"]),
                    "GITHUB_OUTPUT": str(output),
                    "PYTHONDONTWRITEBYTECODE": "1",
                    **override,
                }
                completed = subprocess.run(
                    ["bash", "-c", bundle_step["run"]], cwd=repo,
                    env=env, text=True, capture_output=True,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
                return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())

            valid_bundle = run_bundle("valid", selected_claim_sha=claim_sha)
            self.assertEqual(valid_bundle["verified"], "true")
            self.assertEqual(valid_bundle["replay"], "true")
            self.assertEqual(valid_bundle["generation_id"], "")
            self.assertTrue(result_path.is_file())
            self.assertEqual(
                json.loads(result_path.read_text(encoding="utf-8")), fixture["result"],
            )
            for field, override in selector_tampering.items():
                with self.subTest(bundle_delivery_field=field):
                    self.assertEqual(
                        run_bundle(field, selected_claim_sha=claim_sha, **override)["verified"],
                        "false",
                    )

            git(state_repo, "reset", "--hard", claim_sha)
            (state_repo / index_rel).write_text(
                json.dumps(reordered_index, sort_keys=True) + "\n", encoding="utf-8",
            )
            git(state_repo, "add", index_rel)
            git(state_repo, "commit", "-m", "propose reordered replay generation index")
            reordered_claim_sha = git(state_repo, "rev-parse", "HEAD").stdout.strip()
            self.assertEqual(
                run_bundle("reordered-index", selected_claim_sha=reordered_claim_sha)["verified"],
                "false",
            )
            self.assertTrue(result_path.is_file())
            self.assertEqual(
                json.loads(result_path.read_text(encoding="utf-8")),
                {"status": "retry", "reason": "processor_noop_verification_failed"},
            )

    def test_missing_continuation_artifact_targets_its_existing_generation(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        claim = next(step for step in steps if step.get("id") == "claim")
        script = claim["run"]
        self.assertIn('if [ -n "${TARGET_GENERATION_ID}" ] && [ -n "${INPUT_ERROR}" ]; then', script)
        self.assertIn("--target-generation-id", script)
        self.assertIn("--input-error input_expired", script)
        self.assertIn("--input-error artifact_missing", script)
        self.assertEqual(claim["env"]["INPUT_EXPIRED"], "${{ steps.input_artifact.outputs.expired }}")

    def test_trusted_redelivery_selects_its_exact_existing_generation_and_artifact(self) -> None:
        select_step = next(step for step in self.workflow["jobs"]["process"]["steps"] if step.get("id") == "select")
        with tempfile.TemporaryDirectory(prefix="catalogue-redelivery-select-") as temp:
            root = pathlib.Path(temp)
            (root / "scripts").mkdir()
            (root / "scripts/upstream_catalogue_derivation.py").write_bytes(
                (ROOT / "scripts/upstream_catalogue_derivation.py").read_bytes(),
            )
            state = root / "state"
            generation_id = "a" * 64
            expires_at = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=5)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            checkpoint = {
                "schema_version": "datapan.upstream-catalogue-checkpoint.v1",
                "source_id": "data_go_kr",
                "generation_id": generation_id,
                "status": "ready",
                "last_observation": {"producer_run_id": "12345"},
                "input_artifacts": [{
                    "run_id": "12345", "name": "upstream-catalog-refresh-12345",
                    "artifact_id": "987", "expires_at": expires_at,
                    "candidate_sha256": "b" * 64,
                }],
            }
            canonical = json.dumps(checkpoint, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            checkpoint["checkpoint_sha256"] = hashlib.sha256(canonical).hexdigest()
            source_dir = state / "sources/data_go_kr"
            (source_dir / "generations").mkdir(parents=True)
            (source_dir / "generations" / f"{generation_id}.json").write_text(
                json.dumps(checkpoint, sort_keys=True) + "\n", encoding="utf-8",
            )
            (source_dir / "index.json").write_text(json.dumps({
                "schema_version": "datapan.upstream-catalogue-checkpoint.v1",
                "generations": [{"generation_id": generation_id}],
            }), encoding="utf-8")
            output = root / "github-output"
            result = subprocess.run(
                ["bash", "-c", select_step["run"]], cwd=root,
                env={
                    **os.environ,
                    "EVENT_NAME": "workflow_run",
                    "EVENT_PRODUCER_RUN_ID": "12345",
                    "EVENT_PRODUCER_HEAD_SHA": "c" * 40,
                    "EVENT_PRODUCER_RUN_ATTEMPT": "1",
                    "INPUT_PRODUCER_RUN_ID": "",
                    "REPOSITORY": REPOSITORY,
                    "STATE_DIR": str(state),
                    "GITHUB_OUTPUT": str(output),
                },
                text=True, capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
            self.assertEqual(outputs["generation_id"], generation_id)
            self.assertEqual(outputs["expected_input_artifact_id"], "")
            self.assertEqual(outputs["expected_producer_attempt"], "1")
            self.assertEqual(outputs["expected_input_name"], "upstream-catalog-refresh-12345")

    def test_bare_dispatch_consumes_same_exact_handoff_as_schedule(self) -> None:
        select_step = next(step for step in self.workflow["jobs"]["process"]["steps"] if step.get("id") == "select")
        with tempfile.TemporaryDirectory(prefix="catalogue-scheduled-handoff-select-") as temp:
            root = pathlib.Path(temp)
            state = root / "state"
            generation_id = "a" * 64
            old_checkpoint = {
                "schema_version": "datapan.upstream-catalogue-checkpoint.v1",
                "source_id": "data_go_kr", "generation_id": generation_id,
                "status": "ready", "outcome": {"detail_retry_count": 1},
                "last_progress_at": "2026-10-01T00:00:00Z",
                "generation_inputs": {"candidate_sha256": "b" * 64},
                "input_artifacts": [{
                    "run_id": "100", "name": "upstream-catalog-refresh-100",
                    "artifact_id": "1100", "expires_at": "2026-11-01T00:00:00Z",
                    "candidate_sha256": "b" * 64,
                }],
            }
            canonical = json.dumps(old_checkpoint, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            old_checkpoint["checkpoint_sha256"] = hashlib.sha256(canonical).hexdigest()
            source_dir = state / "sources/data_go_kr"
            (source_dir / "generations").mkdir(parents=True)
            (source_dir / "generations" / f"{generation_id}.json").write_text(
                json.dumps(old_checkpoint, sort_keys=True) + "\n", encoding="utf-8",
            )
            (source_dir / "index.json").write_text(json.dumps({
                "schema_version": "datapan.upstream-catalogue-checkpoint.v1",
                "generations": [{"generation_id": generation_id}],
            }), encoding="utf-8")
            output = root / "github-output"
            observed = []
            for event in ("schedule", "workflow_dispatch"):
                result = subprocess.run(
                    ["bash", "-c", select_step["run"]], cwd=root,
                    env={
                        **os.environ,
                        "EVENT_NAME": event, "EVENT_PRODUCER_RUN_ID": "", "EVENT_PRODUCER_HEAD_SHA": "",
                        "INPUT_PRODUCER_RUN_ID": "", "INPUT_RECOVER_FAILED_PROCESSOR_RUN_ID": "",
                        "HANDOFF_AVAILABLE": "true", "HANDOFF_PRODUCER_RUN_ID": "200",
                        "HANDOFF_PRODUCER_HEAD_SHA": "c" * 40, "HANDOFF_RUN_ATTEMPT": "2",
                        "HANDOFF_RUN_STARTED_AT": "2026-10-04T00:00:00Z",
                        "HANDOFF_ARTIFACT_ID": "1200", "HANDOFF_ARTIFACT_NAME": "upstream-catalog-refresh-200",
                        "HANDOFF_ARTIFACT_EXPIRES_AT": "2026-11-02T00:00:00Z",
                        "HANDOFF_ARTIFACT_DIGEST": "d" * 64, "HANDOFF_ARTIFACT_SIZE": "1234",
                        "REPOSITORY": REPOSITORY, "STATE_DIR": str(state), "GITHUB_OUTPUT": str(output),
                    },
                    text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
                self.assertEqual(outputs["decision"], "process")
                self.assertEqual(outputs["producer_run_id"], "200")
                self.assertEqual(outputs["expected_producer_attempt"], "2")
                self.assertEqual(outputs["expected_input_artifact_id"], "1200")
                self.assertEqual(outputs["generation_id"], "")
                self.assertEqual(outputs["expected_input_digest"], "d" * 64)
                self.assertEqual(outputs["expected_input_size"], "1234")
                self.assertEqual(outputs["expected_producer_started_at"], "2026-10-04T00:00:00Z")
                observed.append(outputs)
            self.assertEqual(observed[0], observed[1])

    def selection_fixture(self):
        temp = tempfile.TemporaryDirectory(prefix="catalogue-expiry-select-")
        self.addCleanup(temp.cleanup)
        root = pathlib.Path(temp.name)
        (root / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
        return root

    def run_selection_step(self, root, step_name, *, succeed=True, **overrides):
        steps = self.workflow["jobs"]["process"]["steps"]
        step = next(step for step in steps if step.get("id") == step_name or step["name"] == step_name)
        output = root / "step-outputs"
        output.write_text("", encoding="utf-8")
        env = {
            **os.environ, "STATE_DIR": str(root / "state"), "EVENT_NAME": "workflow_dispatch",
            "INPUT_PRODUCER_RUN_ID": "", "INPUT_RECOVER_FAILED_PROCESSOR_RUN_ID": "",
            "HANDOFF_AVAILABLE": "false", "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(root / "summary"), "REPOSITORY": REPOSITORY,
            "DEFAULT_BRANCH": "main", "GITHUB_RUN_ID": "1000", "GITHUB_RUN_ATTEMPT": "1",
            "PRODUCER_RUN_ID": "", "PRODUCER_HEAD_SHA": "", "PROCESSOR_HEAD_SHA": "",
            **overrides,
        }
        # Exercise the YAML's real shell and embedded Python with a fixed UTC clock.
        clock = f'''python3() {{ {shlex.quote(sys.executable)} -c '
import datetime, sys
class Fixed(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 4, 0, 42, 16, tzinfo=datetime.timezone.utc).astimezone(tz)
datetime.datetime = Fixed
if sys.argv[1] == "-":
    sys.argv = sys.argv[1:]
    exec(compile(sys.stdin.read(), "<workflow>", "exec"))
elif sys.argv[1] == "-c":
    source = sys.argv[2]
    sys.argv = sys.argv[1:2] + sys.argv[3:]
    exec(source)
else:
    import runpy
    sys.argv = sys.argv[1:]
    sys.path.insert(0, "scripts")
    runpy.run_path(sys.argv[0], run_name="__main__")
' "$@"; }}\n'''
        body = re.sub(r"\$\{\{[^}]+\}\}", "", step["run"])
        result = subprocess.run(["bash", "-c", clock + body], cwd=root, env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, succeed, result.stderr or result.stdout)
        return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())

    def expiry_checkpoint(self, generation_id, run_id, expiry, **overrides):
        return {
            "schema_version": "datapan.upstream-catalogue-checkpoint.v1",
            "source_id": "data_go_kr", "generation_id": generation_id, "status": "enriching",
            "generation_inputs": {"candidate_sha256": "b" * 64},
            "last_progress_at": "2026-11-04T14:28:10Z",
            "last_observation": {"producer_run_id": run_id},
            "input_artifacts": [{
                "run_id": run_id, "name": f"upstream-catalog-refresh-{run_id}",
                "artifact_id": "13284662583", "expires_at": expiry, "candidate_sha256": "b" * 64,
            }],
            "lease": None, "output_artifact": None,
            **overrides,
        }

    def write_selection_state(self, root, *checkpoints):
        state = root / "state/sources/data_go_kr"
        (state / "generations").mkdir(parents=True, exist_ok=True)
        for checkpoint in checkpoints:
            digest = PROCESSOR.seal_checkpoint(checkpoint)
            (state / "generations" / f"{checkpoint['generation_id']}.json").write_text(json.dumps(digest))
        (state / "index.json").write_text(json.dumps({
            "schema_version": "datapan.upstream-catalogue-checkpoint.v1",
            "generations": [{"generation_id": item["generation_id"]} for item in checkpoints],
        }))

    def test_explicit_producer_and_recovery_bypass_discovery(self) -> None:
        root = self.selection_fixture()
        generation = "a" * 64
        self.write_selection_state(root, self.expiry_checkpoint(
            generation, "12345", "2026-12-04T00:42:16Z",
            fencing_token=1, lease={"owner_run_id": "23456-2", "fencing_token": 1, "expires_at": "2026-11-04T15:13:10Z"},
            request_reservation={"owner_run_id": "23456-2", "generation_id": generation},
            output_artifact={"run_id": "23456", "name": "upstream-catalogue-processing-23456-2"},
        ))
        explicit = self.run_selection_step(root, "select", HANDOFF_AVAILABLE="", INPUT_PRODUCER_RUN_ID="12345")
        self.assertEqual((explicit["decision"], explicit["generation_id"]), ("process", generation))
        recovery = self.run_selection_step(root, "select", HANDOFF_AVAILABLE="", INPUT_RECOVER_FAILED_PROCESSOR_RUN_ID="23456")
        self.assertEqual((recovery["decision"], recovery["generation_id"], recovery["recover_failed_attempt"]), ("recover", generation, "2"))
        self.assertEqual(self.run_selection_step(
            root, "select", succeed=False, HANDOFF_AVAILABLE="",
            INPUT_PRODUCER_RUN_ID="12345", INPUT_RECOVER_FAILED_PROCESSOR_RUN_ID="23456",
        ), {})

    def test_discovery_error_does_not_fall_back(self) -> None:
        root = self.selection_fixture()
        self.write_selection_state(root)
        gh = root / "gh"
        gh.write_text("#!/bin/sh\nexit 1\n")
        gh.chmod(0o755)
        self.assertEqual(self.run_selection_step(
            root, "handoff", succeed=False, PATH=f"{root}:{os.environ['PATH']}",
        ), {})
        for event in ("schedule", "workflow_dispatch"):
            self.assertEqual(self.run_selection_step(
                root, "select", succeed=False, EVENT_NAME=event, HANDOFF_AVAILABLE="",
            ), {})

    def test_no_handoff_skips_expired_oldest_and_selects_next(self) -> None:
        root = self.selection_fixture()
        generation = "3c42a42c63f97128ca2e0c96564c788490915457417b9cbb2bd20ddd7e5688d2"
        expired = self.expiry_checkpoint(
            generation, "41748189702", "2026-12-04T00:42:16Z",
            lease={"expires_at": "2026-11-04T15:13:10Z"},
            output_artifact={"artifact_id": None, "expires_at": "2026-12-04T14:28:10Z"},
        )
        next_cp = self.expiry_checkpoint("e" * 64, "333", "2026-12-04T00:42:17Z", last_progress_at="2026-11-05T00:00:00Z")
        tied_cp = self.expiry_checkpoint("f" * 64, "444", "2026-12-04T00:42:17Z", last_progress_at=next_cp["last_progress_at"])
        self.write_selection_state(root, tied_cp, next_cp, expired)
        selected = self.run_selection_step(root, "select")
        self.assertEqual(selected, self.run_selection_step(root, "select", EVENT_NAME="schedule"))
        self.assertEqual((selected["decision"], selected["generation_id"], selected["producer_run_id"]), ("process", "e" * 64, "333"))
        self.assertEqual(json.loads(selected["expiry_selection"]), {
            "evaluated_at": "2026-12-04T00:42:16Z",
            "skipped_generations": [{
                "generation_id": generation, "checkpoint_sha256": PROCESSOR.seal_checkpoint(expired)["checkpoint_sha256"],
                "reason": "no_live_lease_all_inputs_expired_no_live_bound_output",
            }],
        })
        expired["lease"]["expires_at"] = "2026-12-04T00:42:17Z"
        self.write_selection_state(root, next_cp, expired)
        self.assertEqual(self.run_selection_step(root, "select", succeed=False), {})
        expired["input_artifacts"][0]["expires_at"] = "2026-02-30T00:42:16Z"
        self.write_selection_state(root, next_cp, expired)
        self.assertEqual(self.run_selection_step(root, "select", succeed=False), {})
        expired["input_artifacts"][0]["expires_at"] = "2026-12-04T00:42:16Z"
        expired["input_artifacts"].append(dict(expired["input_artifacts"][0], artifact_id="555"))
        self.write_selection_state(root, next_cp, expired)
        self.assertEqual(self.run_selection_step(root, "select", succeed=False), {})
        path = root / f"state/sources/data_go_kr/generations/{generation}.json"
        path.write_text(path.read_text().replace("enriching", "composing"))
        self.assertEqual(self.run_selection_step(root, "select", succeed=False), {})

    def test_selects_live_matching_input_not_latest_expired_input(self) -> None:
        root = self.selection_fixture()
        cp = self.expiry_checkpoint("a" * 64, "100", "2026-12-10T00:00:00Z")
        cp["input_artifacts"].append(dict(
            cp["input_artifacts"][0], run_id="200", name="upstream-catalog-refresh-200",
            artifact_id="2000", expires_at="2026-12-01T00:00:00Z",
        ))
        self.write_selection_state(root, cp)
        selected = self.run_selection_step(root, "select")
        self.assertEqual(selected["producer_run_id"], "100")
        self.assertEqual(selected["expected_input_artifact_id"], "13284662583")
        self.assertNotIn("expiry_selection", selected)
        cp["input_artifacts"].pop(0)
        for live_evidence in (
            {"lease": {"expires_at": "2026-12-10T00:00:00Z"}},
            {"output_artifact": {"artifact_id": "77", "expires_at": "2026-12-10T00:00:00Z"}},
        ):
            self.write_selection_state(root, dict(cp, **live_evidence))
            self.assertEqual(self.run_selection_step(root, "select", succeed=False), {})

    def test_collection_failure_receipt_does_not_block_later_runnable_generation(self) -> None:
        root = self.selection_fixture()
        failure = self.expiry_checkpoint(
            "a" * 64, "100", "2026-12-10T00:00:00Z", status="retry",
            generation_inputs={"candidate_sha256": None, "observation_failure_sha256": "c" * 64},
            last_observation={"producer_run_id": "100", "collection_status": "failure"},
            outcome={"reason": "collection_failure"}, request_reservation=None,
        )
        failure["input_artifacts"][0].update(candidate_sha256=None, evidence_sha256="c" * 64)
        runnable = self.expiry_checkpoint("e" * 64, "200", "2026-12-10T00:00:00Z")
        self.write_selection_state(root, failure, runnable)
        self.assertEqual(self.run_selection_step(root, "select")["generation_id"], runnable["generation_id"])
        failure["input_artifacts"][0]["candidate_sha256"] = "b" * 64
        self.write_selection_state(root, failure, runnable)
        self.assertEqual(self.run_selection_step(root, "select", succeed=False), {})

    def test_empty_index_with_orphaned_active_checkpoint_is_not_idle(self) -> None:
        root = self.selection_fixture()
        self.write_selection_state(root, self.expiry_checkpoint("a" * 64, "100", "2026-12-10T00:00:00Z"))
        self.write_selection_state(root)
        self.assertEqual(self.run_selection_step(root, "select", succeed=False), {})

    def failure_gate_runs(self, selected, bundle, publish):
        step = next(step for step in self.workflow["jobs"]["process"]["steps"]
                    if step["name"] == "Fail non-ready or interrupted processing runs after receipts are uploaded")
        context = {"select": selected, "bundle_check": bundle, "publish_result": publish}
        expr = step["if"].replace("always()", "True").replace("&&", " and ").replace("||", " or ")
        expr = re.sub(r"!(?!=)", " not ", expr)
        expr = re.sub(r"steps\.(\w+)\.outputs\.(\w+)", lambda m: repr(context[m[1]].get(m[2], "")), expr)
        expr = re.sub(r"steps\.(upload|upload_expiry_selection)\.outcome", "'success'", expr)
        return eval(expr, {"__builtins__": {}})

    def selection_receipt(self, root, selected):
        decision = selected["decision"]
        bundle = self.run_selection_step(root, "bundle_check", DECISION=decision, EXPIRY_SELECTION=selected.get("expiry_selection", ""))
        self.run_selection_step(
            root, "Ensure the processor artifact contains an actionable result", DECISION=decision,
            BUNDLE_CHECK_OUTCOME="success", BUNDLE_CHECK_VERIFIED=bundle["verified"],
        )
        publish = self.run_selection_step(root, "publish_result", DECISION=decision)
        steps = self.workflow["jobs"]["process"]["steps"]
        upload = next(step for step in steps if step.get("id") == "upload")
        artifact = root / upload["with"]["path"]
        self.assertEqual(upload["if"], "always()")
        expiry_upload = next(step for step in steps if step.get("id") == "upload_expiry_selection")
        self.assertEqual(expiry_upload["if"], "always() && steps.select.outputs.expiry_selection != ''")
        return bundle, publish, artifact, root / expiry_upload["with"]["path"]

    def test_all_expired_uploads_blocked_receipt_without_state_write(self) -> None:
        root = self.selection_fixture()
        generation = "a" * 64
        self.write_selection_state(root, self.expiry_checkpoint(generation, "100", "2026-12-04T00:42:16Z"))
        def state_files():
            return {path: path.read_bytes() for path in (root / "state").rglob("*.json")}
        before = state_files()
        selected = self.run_selection_step(root, "select")
        self.assertEqual(selected["decision"], "blocked_expired")
        self.assertNotIn("producer_run_id", selected)
        bundle, publish, artifact, expiry_receipt = self.selection_receipt(root, selected)
        self.assertEqual(bundle["verified"], "false")
        self.assertEqual(publish["status"], "retry")
        self.assertEqual(publish["state_publication_status"], "not_required")
        self.assertEqual(json.loads((artifact / "upstream-catalogue-processing-result.json").read_text()), {
            "status": "retry", "reason": "all_active_generations_expired",
        })
        self.assertEqual(json.loads(expiry_receipt.read_text()), json.loads(selected["expiry_selection"]))
        self.assertIn("all_active_generations_expired", (root / "summary").read_text())
        self.assertIn(PROCESSOR.seal_checkpoint(self.expiry_checkpoint(generation, "100", "2026-12-04T00:42:16Z"))["checkpoint_sha256"], (root / "summary").read_text())
        self.assertEqual(state_files(), before)
        self.assertTrue(self.failure_gate_runs(selected, bundle, publish))

    def test_empty_queue_still_reports_verified_idle(self) -> None:
        root = self.selection_fixture()
        self.write_selection_state(root)
        selected = self.run_selection_step(root, "select")
        self.assertEqual(selected, {"decision": "idle", "idle_reason": "no_active_generation"})
        bundle, publish, artifact, expiry_receipt = self.selection_receipt(root, selected)
        self.assertEqual(bundle["verified"], "true")
        self.assertEqual(publish["status"], "idle")
        self.assertEqual(publish["state_publication_status"], "not_required")
        self.assertEqual(json.loads((artifact / "upstream-catalogue-processing-result.json").read_text()), {
            "status": "idle", "reason": "no_active_generation",
        })
        self.assertFalse(expiry_receipt.exists())
        self.assertFalse(self.failure_gate_runs(selected, bundle, publish))

    def test_valid_marker_result_digest_survives_bundle_and_actionable_receipt_steps(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        bundle_step = next(step for step in steps if step.get("id") == "bundle_check")
        ensure_step = next(step for step in steps if step.get("name", "").startswith("Ensure the processor artifact"))

        with tempfile.TemporaryDirectory(prefix="catalogue-marker-result-") as temp:
            repo = pathlib.Path(temp)
            root = repo / "datapan-registry/.datapan/ci/upstream-catalogue-processing"
            root.mkdir(parents=True)
            generation_id = "f" * 64
            result = {
                "status": "quarantined", "generation_id": generation_id,
                "reason": "input_artifact_missing", "attempts_consumed": 0,
                "observed_at": "2026-10-01T00:00:00Z",
                "last_heartbeat_at": "2026-10-01T00:01:00Z",
                "last_progress_at": "2026-10-01T00:01:00Z",
                "processing_replay": False, "candidate_available": False,
                "source_id": "data_go_kr", "producer_run_id": "12345",
                "processor_run_id": "777-1", "processor_artifact_run_id": "777",
            }
            result_path = root / "upstream-catalogue-processing-result.json"
            result_bytes = (json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
            result_path.write_bytes(result_bytes)
            entries = [{
                "path": result_path.name,
                "sha256": hashlib.sha256(result_bytes).hexdigest(),
                "bytes": len(result_bytes),
            }]
            canonical = lambda value: json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            checkpoint = {
                "schema_version": "datapan.upstream-catalogue-checkpoint.v1",
                "generation_id": generation_id,
                "status": "quarantined",
                "output_digests": entries,
                "output_artifact": {
                    "repository": REPOSITORY, "run_id": "777",
                    "name": "upstream-catalogue-processing-777-1",
                    "artifact_id": None, "expires_at": "2026-10-31T00:00:00Z",
                    "bundle_manifest_sha256": hashlib.sha256(canonical(entries)).hexdigest(),
                },
            }
            checkpoint["checkpoint_sha256"] = hashlib.sha256(canonical(checkpoint)).hexdigest()
            (root / "upstream-catalogue-checkpoint-receipt.json").write_text(
                json.dumps(checkpoint, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8",
            )

            output = repo / "bundle-output"
            env = {
                **os.environ,
                "DECISION": "process",
                "PROCESSOR_RUN_ID": "777-1",
                "PROCESSOR_ARTIFACT_RUN_ID": "777",
                "PRODUCER_RUN_ID": "12345",
                "REPOSITORY": REPOSITORY,
                "GITHUB_OUTPUT": str(output),
            }
            result_run = subprocess.run(["bash", "-c", bundle_step["run"]], cwd=repo, env=env, text=True, capture_output=True)
            self.assertEqual(result_run.returncode, 0, result_run.stderr or result_run.stdout)
            self.assertIn("verified=true", output.read_text(encoding="utf-8"))
            self.assertIn("candidate_available=false", output.read_text(encoding="utf-8"))
            self.assertEqual(hashlib.sha256(result_path.read_bytes()).hexdigest(), entries[0]["sha256"])

            ensure_env = {
                **os.environ,
                "BUNDLE_CHECK_OUTCOME": "success",
                "BUNDLE_CHECK_VERIFIED": "true",
            }
            ensure_run = subprocess.run(["bash", "-c", ensure_step["run"]], cwd=repo, env=ensure_env, text=True, capture_output=True)
            self.assertEqual(ensure_run.returncode, 0, ensure_run.stderr or ensure_run.stdout)
            self.assertEqual(hashlib.sha256(result_path.read_bytes()).hexdigest(), entries[0]["sha256"])

            final_gate = next(step for step in steps if step.get("name", "").startswith("Fail non-ready"))
            self.assertIn("outputs.status == 'quarantined'", final_gate["if"])
            self.assertIn("outputs.candidate_available == 'false'", final_gate["if"])
            self.assertIn("steps.bundle_check.outputs.verified == 'true'", final_gate["if"])
            self.assertIn("outputs.state_publication_status == 'published'", final_gate["if"])

    def test_ready_bundle_verifies_exact_eight_file_order_including_result(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        bundle_step = next(step for step in steps if step.get("id") == "bundle_check")
        ensure_step = next(step for step in steps if step.get("name", "").startswith("Ensure the processor artifact"))
        bundle_order = [
            "composed-candidate.registry.json", "ready-scope.registry.json", "semantic-diff.json",
            "regeneration-queue.json", "quarantine.json", "composition-receipt.json",
            "upstream-catalogue-enrichment-evidence.json", "upstream-catalogue-processing-result.json",
        ]

        with tempfile.TemporaryDirectory(prefix="catalogue-ready-eight-") as temp:
            repo = pathlib.Path(temp)
            root = repo / "datapan-registry/.datapan/ci/upstream-catalogue-processing"
            root.mkdir(parents=True)
            generation_id = "e" * 64
            payloads = {
                "composed-candidate.registry.json": {"schema_version": "datapan.registry.v1", "apis": []},
                "ready-scope.registry.json": {"schema_version": "datapan.registry.v1", "apis": []},
                "semantic-diff.json": {"changes": []},
                "regeneration-queue.json": {"items": []},
                "quarantine.json": {"items": []},
                "composition-receipt.json": {"status": "ready_scoped"},
                "upstream-catalogue-enrichment-evidence.json": {"records": []},
                "upstream-catalogue-processing-result.json": {
                    "status": "ready", "generation_id": generation_id,
                    "reason": "scoped_candidate_ready_pending_outcomes_retained",
                    "processing_replay": False, "candidate_available": True,
                    "source_id": "data_go_kr", "producer_run_id": "12345",
                    "processor_run_id": "777-1", "processor_artifact_run_id": "777",
                },
            }
            entries = []
            for name in bundle_order:
                path = root / name
                content = (json.dumps(payloads[name], ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
                path.write_bytes(content)
                entries.append({"path": name, "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)})

            canonical = lambda value: json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            checkpoint = {
                "schema_version": "datapan.upstream-catalogue-checkpoint.v1",
                "generation_id": generation_id,
                "status": "ready",
                "output_digests": entries,
                "output_artifact": {
                    "repository": REPOSITORY, "run_id": "777",
                    "name": "upstream-catalogue-processing-777-1",
                    "artifact_id": None, "expires_at": "2026-10-31T00:00:00Z",
                    "bundle_manifest_sha256": hashlib.sha256(canonical(entries)).hexdigest(),
                },
            }
            checkpoint["checkpoint_sha256"] = hashlib.sha256(canonical(checkpoint)).hexdigest()
            (root / "upstream-catalogue-checkpoint-receipt.json").write_text(
                json.dumps(checkpoint, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8",
            )

            output = repo / "bundle-output"
            env = {
                **os.environ,
                "DECISION": "process",
                "PROCESSOR_RUN_ID": "777-1",
                "PROCESSOR_ARTIFACT_RUN_ID": "777",
                "PRODUCER_RUN_ID": "12345",
                "REPOSITORY": REPOSITORY,
                "GITHUB_OUTPUT": str(output),
            }
            checked = subprocess.run(["bash", "-c", bundle_step["run"]], cwd=repo, env=env, text=True, capture_output=True)
            self.assertEqual(checked.returncode, 0, checked.stderr or checked.stdout)
            outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
            self.assertEqual(outputs["verified"], "true")
            self.assertEqual(outputs["status"], "ready")
            self.assertEqual(outputs["candidate_available"], "true")
            self.assertEqual([entry["path"] for entry in entries], bundle_order)
            result_hash = entries[-1]["sha256"]
            self.assertEqual(hashlib.sha256((root / bundle_order[-1]).read_bytes()).hexdigest(), result_hash)

            ensured = subprocess.run(
                ["bash", "-c", ensure_step["run"]], cwd=repo,
                env={**os.environ, "BUNDLE_CHECK_OUTCOME": "success", "BUNDLE_CHECK_VERIFIED": "true"},
                text=True, capture_output=True,
            )
            self.assertEqual(ensured.returncode, 0, ensured.stderr or ensured.stdout)
            self.assertEqual(hashlib.sha256((root / bundle_order[-1]).read_bytes()).hexdigest(), result_hash)

    def test_only_the_trusted_collector_revision_is_checked_out_and_no_publication_is_wired(self) -> None:
        producer = next(step for step in self.workflow["jobs"]["process"]["steps"] if step.get("id") == "producer")
        script = producer["run"]
        self.assertIn('"path": ".github/workflows/upstream-catalog-refresh.yml"', script)
        self.assertIn('value.get("path") != expected["path"]', script)
        self.assertIn('value.get("event") not in {"schedule", "workflow_dispatch"}', script)
        self.assertIn('git worktree add --detach ../datapan-registry "${source_sha}"', script)
        self.assertFalse(any("pull_request" in trigger for trigger in self.workflow["on"]))
        self.assertFalse(any("canonical-update" in step.get("name", "") for step in self.workflow["jobs"]["process"]["steps"]))
        self.assertNotIn("pull-requests: write", self.text)

    def test_artifact_step_downloads_and_revalidates_the_exact_admitted_artifact(self) -> None:
        steps = self.workflow["jobs"]["process"]["steps"]
        artifact_step = next(step for step in steps if step.get("id") == "input_artifact")
        script = artifact_step["run"]
        self.assertNotIn("gh run download", script)
        self.assertIn('actions/artifacts/${ARTIFACT_ID}/zip', script)
        self.assertIn('actions/artifacts/${ARTIFACT_ID}', script)
        self.assertIn('actions/runs/${PRODUCER_RUN_ID}', script)
        self.assertIn('archive_sha != env["ARTIFACT_DIGEST"]', script)
        self.assertIn('size <= 268435456', script)

        with tempfile.TemporaryDirectory(prefix="catalogue-artifact-step-") as temp:
            root = pathlib.Path(temp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_gh = fake_bin / "gh"
            fake_gh.write_text(
                "#!/bin/sh\n"
                "[ \"$1\" = api ] || exit 9\n"
                "endpoint=\n"
                "for arg in \"$@\"; do endpoint=$arg; done\n"
                "printf '%s\\n' \"$endpoint\" >> \"$GH_CALL_LOG\"\n"
                "case \"$endpoint\" in\n"
                "  */actions/artifacts/987/zip) cat \"$GH_FIXTURE_ZIP\" ;;\n"
                "  */actions/artifacts/987) cat \"$GH_FIXTURE_METADATA\" ;;\n"
                "  */actions/runs/12345) cat \"$GH_FIXTURE_RUN\" ;;\n"
                "  *) exit 9 ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            fake_gh.chmod(0o755)

            bundle_path = root / "collector.zip"
            candidate_bytes = b"[]\n"
            diff_bytes = b"{}\n"
            evidence = {
                "source_id": "data_go_kr",
                "observed_at": "2026-10-04T00:01:00Z",
                "collection": {"succeeded": True},
                "snapshot": {"sha256": hashlib.sha256(candidate_bytes).hexdigest()},
                "diff": {"sha256": hashlib.sha256(diff_bytes).hexdigest()},
            }
            with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("candidate.registry.json", candidate_bytes)
                archive.writestr("catalog-diff.json", diff_bytes)
                archive.writestr("upstream-refresh-evidence.json", json.dumps(evidence))
                archive.writestr("upstream-refresh-work-packet.json", "{}\n")
            archive_bytes = bundle_path.read_bytes()
            digest = hashlib.sha256(archive_bytes).hexdigest()
            expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            created = "2026-10-04T00:01:30Z"
            metadata_path = root / "metadata.json"
            metadata_path.write_text(json.dumps({
                "id": 987, "name": "upstream-catalog-refresh-12345", "expires_at": expires,
                "created_at": created, "expired": False, "digest": f"sha256:{digest}",
                "size_in_bytes": len(archive_bytes),
                "workflow_run": {
                    "id": 12345, "head_sha": "a" * 40,
                    "repository_id": 111, "head_repository_id": 111,
                },
            }), encoding="utf-8")
            run_path = root / "run.json"
            run_path.write_text(json.dumps({
                "id": 12345, "name": "Upstream catalog refresh",
                "path": ".github/workflows/upstream-catalog-refresh.yml",
                "repository": {"id": 111, "full_name": REPOSITORY},
                "head_repository": {"id": 111, "full_name": REPOSITORY},
                "head_branch": "main", "head_sha": "a" * 40,
                "event": "schedule", "html_url": f"https://github.com/{REPOSITORY}/actions/runs/12345",
                "run_attempt": 1, "status": "completed", "conclusion": "success",
                "run_started_at": "2026-10-04T00:00:00Z", "updated_at": "2026-10-04T00:02:00Z",
            }), encoding="utf-8")
            env = {
                **os.environ,
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
                "GH_FIXTURE_METADATA": str(metadata_path),
                "GH_FIXTURE_RUN": str(run_path),
                "GH_FIXTURE_ZIP": str(bundle_path),
                "GH_CALL_LOG": str(root / "gh-calls.log"),
                "GITHUB_OUTPUT": str(root / "github-output"),
                "REPOSITORY": REPOSITORY,
                "DEFAULT_BRANCH": "main",
                "PRODUCER_RUN_ID": "12345", "PRODUCER_HEAD_SHA": "a" * 40,
                "PRODUCER_ATTEMPT": "1", "PRODUCER_RUN_STARTED_AT": "2026-10-04T00:00:00Z",
                "PRODUCER_RUN_COMPLETED_AT": "2026-10-04T00:01:45Z",
                "PRODUCER_RUN_UPDATED_AT": "2026-10-04T00:02:00Z",
                "OBSERVE_JOB_STARTED_AT": "2026-10-04T00:00:30Z",
                "OBSERVE_JOB_COMPLETED_AT": "2026-10-04T00:01:45Z",
                "ARTIFACT_ID": "987", "ARTIFACT_NAME": "upstream-catalog-refresh-12345",
                "ARTIFACT_EXPIRES_AT": expires, "ARTIFACT_CREATED_AT": created,
                "ARTIFACT_DIGEST": digest, "ARTIFACT_SIZE": str(len(archive_bytes)),
                "REPOSITORY_ID": "111", "HEAD_REPOSITORY_ID": "111",
                "PRODUCER_EVENT": "schedule",
                "PRODUCER_URL": f"https://github.com/{REPOSITORY}/actions/runs/12345",
            }
            repo = root / "datapan-registry"
            repo.mkdir()
            result = subprocess.run(["bash", "-c", script], cwd=repo, env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            outputs = dict(line.split("=", 1) for line in (root / "github-output").read_text().splitlines())
            self.assertEqual(outputs["found"], "true")
            self.assertEqual(outputs["artifact_id"], "987")
            archive_path = repo / ".datapan/ci/upstream-refresh/collector-artifact.zip"
            self.assertEqual(hashlib.sha256(archive_path.read_bytes()).hexdigest(), digest)
            admission = json.loads((repo / ".datapan/ci/upstream-refresh/collector-admission.json").read_text())
            self.assertEqual(admission["run_attempt"], 1)
            self.assertEqual(admission["archive_sha256"], digest)
            self.assertTrue((repo / ".datapan/ci/upstream-refresh/candidate.registry.json").is_file())
            calls = (root / "gh-calls.log").read_text().splitlines()
            self.assertEqual(calls, [
                f"repos/{REPOSITORY}/actions/artifacts/987",
                f"repos/{REPOSITORY}/actions/artifacts/987/zip",
                f"repos/{REPOSITORY}/actions/runs/12345",
            ])

            invalid_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            invalid_metadata["size_in_bytes"] = 268435457
            metadata_path.write_text(json.dumps(invalid_metadata), encoding="utf-8")
            (root / "gh-calls.log").unlink()
            rejected = subprocess.run(["bash", "-c", script], cwd=repo, env=env, text=True, capture_output=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("metadata changed before download", rejected.stderr)
            self.assertEqual((root / "gh-calls.log").read_text().splitlines(), [
                f"repos/{REPOSITORY}/actions/artifacts/987",
            ])


if __name__ == "__main__":
    unittest.main()
