from __future__ import annotations

import copy
import json
import os
import pathlib
import subprocess
import sys
import unittest


ROOT = pathlib.Path(__file__).parents[1]
TESTS = pathlib.Path(__file__).parent
sys.path.insert(0, str(TESTS))
import test_process_upstream_catalogue_candidate as fixtures  # noqa: E402


PROCESSOR = ROOT / "scripts/process-upstream-catalogue-candidate.py"
STATE_BRANCH = "automation/upstream-catalogue-state"


def git(repo: pathlib.Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        text=True,
        capture_output=True,
    )
    return completed.stdout.strip()


class Issue761QuarantineReplayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.UpstreamCatalogueProcessorTest()
        self.fixture.setUp()
        self.fixture.now = (
            fixtures.MODULE.utc_now()
            .replace(second=0, microsecond=0)
            - fixtures.MODULE.dt.timedelta(minutes=5)
        ).isoformat().replace("+00:00", "Z")
        self.addCleanup(self.fixture.tearDown)

    def init_state_repo(self, state_repo: pathlib.Path, bare_repo: pathlib.Path) -> None:
        subprocess.run(["git", "init", "-b", STATE_BRANCH, str(state_repo)], check=True, capture_output=True)
        git(state_repo, "config", "user.name", "issue-761-fixture")
        git(state_repo, "config", "user.email", "issue-761-fixture@example.test")
        subprocess.run(["git", "init", "--bare", str(bare_repo)], check=True, capture_output=True)
        git(state_repo, "remote", "add", "origin", str(bare_repo))

    def commit_state(self, state_repo: pathlib.Path, message: str) -> str:
        git(state_repo, "add", ".datapan/upstream-catalogue-state")
        subprocess.run(["git", "-C", str(state_repo), "commit", "-m", message], check=True, capture_output=True)
        return git(state_repo, "rev-parse", "HEAD")

    def push_state(self, state_repo: pathlib.Path, *, expected: str | None = None) -> None:
        args = ["push"]
        if expected is not None:
            args.append(f"--force-with-lease=refs/heads/{STATE_BRANCH}:{expected}")
        args.extend(["origin", f"HEAD:refs/heads/{STATE_BRANCH}"])
        git(state_repo, *args)

    def workflow_root(self, label: str) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
        root = self.fixture.root / f"{label}-workflow"
        root.mkdir()
        (root / "bootstrap").symlink_to(ROOT, target_is_directory=True)
        checkout = root / "datapan-registry"
        checkout.mkdir()
        state_repo = root / "state-repo"
        return root, checkout, state_repo

    def run_processor(self, args: object, *, expected_exit: int) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run(
            [sys.executable, "-B", str(PROCESSOR), *self.fixture.namespace_argv(args)],
            cwd=ROOT,
            text=True,
            capture_output=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual(completed.returncode, expected_exit, completed.stderr or completed.stdout)
        return completed

    def test_live_quarantine_keeps_exit_and_status_and_is_not_replayed(self) -> None:
        f = self.fixture
        f.write_real_composer_inputs([], [f.real_link_row()], f.now)
        flow_root, checkout, state_repo = self.workflow_root("quarantine")
        bare_repo = flow_root / "state.git"
        self.init_state_repo(state_repo, bare_repo)
        state_dir = state_repo / ".datapan/upstream-catalogue-state"
        worker_output = f.root / "quarantine-worker-output"

        claim_args = f.authenticated_live_args(
            processor_run_id="777-1", processor_artifact_run_id="777",
            state_dir=state_dir, output_dir=worker_output,
        )
        claim_args.claim_only = True
        claim_code, claim = fixtures.MODULE.process(
            claim_args, fetcher=lambda *_args: self.fail("claim must not call provider"),
        )
        self.assertEqual(claim_code, 0, claim)
        self.assertEqual(claim["status"], "enriching")
        claim_sha = self.commit_state(state_repo, "seed authenticated request reservation")
        self.push_state(state_repo)

        invalid_resume = f.root / "invalid-resume-evidence.json"
        invalid_resume.write_text("{", encoding="utf-8")
        worker_args = copy.deepcopy(claim_args)
        worker_args.claim_only = False
        worker_args.require_durable_reservation = True
        worker_args.resume_enrichment_evidence = invalid_resume
        quarantine_output = checkout / ".datapan/ci/upstream-catalogue-processing"
        worker_args.output_dir = quarantine_output
        worker = self.run_processor(worker_args, expected_exit=3)
        worker_result = json.loads((quarantine_output / "upstream-catalogue-processing-result.json").read_text())
        quarantined = json.loads((quarantine_output / "upstream-catalogue-checkpoint-receipt.json").read_text())
        self.assertEqual(worker_result["status"], "quarantined")
        self.assertEqual(worker_result["reason"], "valueerror")
        self.assertFalse(worker_result["processing_replay"])
        self.assertEqual(quarantined["status"], "quarantined")
        self.assertEqual(quarantined["outcome"]["reason"], "valueerror")
        self.assertEqual(quarantined["generation_id"], claim["generation_id"])
        quarantined_sha = self.commit_state(state_repo, "persist actual quarantined processor result")
        self.push_state(state_repo)

        replay_output = checkout / ".datapan/ci/upstream-catalogue-processing"
        replay_args = f.authenticated_live_args(
            processor_run_id="888-2", processor_artifact_run_id="888",
            state_dir=state_dir, output_dir=replay_output, state_head_sha=quarantined_sha,
        )
        replay = self.run_processor(replay_args, expected_exit=3)
        result = json.loads((replay_output / "upstream-catalogue-processing-result.json").read_text())
        checkpoint_receipt = json.loads((replay_output / "upstream-catalogue-checkpoint-receipt.json").read_text())
        self.assertEqual(result["status"], "quarantined")
        self.assertEqual(result["reason"], "valueerror")
        self.assertEqual(result["generation_id"], claim["generation_id"])
        self.assertFalse(result["processing_replay"])
        self.assertEqual(checkpoint_receipt["status"], "quarantined")
        self.assertFalse((replay_output / fixtures.MODULE.REPLAY_PERSISTENCE_RECEIPT).exists())
        self.assertNotIn("exact_producer_delivery_replay", replay.stdout)
