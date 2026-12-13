from io import BytesIO, StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import promote_runtime_freshness_import as promotion
import catalogue_verified_promotion as verified


class PromotionTest(unittest.TestCase):
    def run_promotion(self):
        promotion.promote(99, "f" * 40, 1, "c" * 64, Path("/artifact"), Path("/datapan"))

    def test_download_retains_exact_zip_and_external_producer_metadata(self):
        receipt = b'{"run_id":"99"}\n'
        report = b'{"results":[]}\n'
        archive_bytes = BytesIO()
        with ZipFile(archive_bytes, "w") as archive:
            archive.writestr("verification.json", report)
            archive.writestr("run-receipt.json", receipt)
        blob = archive_bytes.getvalue()
        digest = verified.digest(blob)
        pin = {"id": 99, "run_number": 125, "head_sha": "f" * 40, "run_attempt": 2, "event": "schedule"}
        started = "2026-10-01T12:00:00Z"
        producer = {**pin, "status": "completed", "conclusion": "success", "run_started_at": started}
        record = {"id": 17, "name": "runtime-freshness-99-consolidated", "expired": False,
                  "created_at": started, "size_in_bytes": len(blob), "digest": f"sha256:{digest}"}
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            with (
                patch.object(promotion, "exact_run", return_value=producer) as exact,
                patch.object(promotion, "api", side_effect=[producer, {"total_count": 1, "artifacts": [record]}]),
                patch.object(promotion, "command", return_value=blob),
            ):
                self.assertEqual(promotion.download(99, 2, directory), (pin["head_sha"], 2, digest))
            self.assertEqual(exact.call_args.kwargs["sha"], pin["head_sha"])
            self.assertEqual((directory / "receipt.zip").read_bytes(), blob)
            self.assertEqual((directory / "verification.json").read_bytes(), report)
            self.assertEqual((directory / "run-receipt.json").read_bytes(), receipt)
            self.assertEqual((directory / "meta").read_bytes(), f"17\tsha256:{digest}\n".encode())
            self.assertEqual(json.loads((directory / "producer.json").read_bytes()), pin)

    def test_advanced_main_requires_new_candidate_and_new_exact_check(self):
        bases = ["a" * 40, "b" * 40]
        heads = ["d" * 40, "e" * 40]
        with (
            patch.object(promotion, "git", side_effect=lambda *a: (bases.pop(0) if a[0] == "rev-parse" else "")),
            patch.object(promotion, "prepare", side_effect=heads) as prepare,
            patch.object(promotion, "exact_release_check") as verify,
            patch.object(promotion, "remote_tip", return_value="b" * 40),
            patch.object(promotion, "land", return_value=True) as land,
        ):
            self.run_promotion()
        self.assertEqual([c.args[0] for c in prepare.call_args_list], ["a" * 40, "b" * 40])
        self.assertEqual(verify.call_args_list, [call(promotion.BRANCH_PREFIX + head, head) for head in heads])
        land.assert_called_once_with("b" * 40, "e" * 40)

    def test_apply_timeout_exits_without_retry_commit_verification_or_landing(self):
        base, revision, artifact_sha = "a" * 40, "f" * 40, "c" * 64
        argv = ["promote", "--run-id", "99", "--datapan", "/datapan"]
        with (
            patch.object(promotion.sys, "argv", argv),
            patch.object(promotion.sys, "stderr", new_callable=StringIO) as stderr,
            patch.object(promotion, "download", return_value=(revision, 1, artifact_sha)),
            patch.object(promotion, "git", return_value=base) as git,
            patch.object(promotion.subprocess, "run", side_effect=subprocess.TimeoutExpired(
                "scripts/apply-runtime-freshness-import.py", 1200,
            )) as run,
            patch.object(promotion, "exact_release_check") as verify,
            patch.object(promotion, "land") as land,
        ):
            self.assertEqual(promotion.main(), 1)
        self.assertIn("timed out after 1200 seconds", stderr.getvalue())
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][1:4], ["-I", "-B", "scripts/apply-runtime-freshness-import.py"])
        self.assertEqual(run.call_args.kwargs["timeout"], 1200)
        self.assertEqual(git.call_args_list, [
            call("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main"),
            call("rev-parse", "origin/main"),
            call("merge-base", "--is-ancestor", revision, base),
            call("checkout", "--detach", base),
        ])
        verify.assert_not_called()
        land.assert_not_called()

    def test_exact_check_failure_leaves_main_untouched_and_cleans_branch(self):
        head = "d" * 40
        with (
            patch.object(promotion, "git", return_value="a" * 40) as git,
            patch.object(promotion, "prepare", return_value=head),
            patch.object(promotion, "exact_release_check", side_effect=verified.GateError("verification failed")),
            patch.object(promotion, "land") as land,
            self.assertRaisesRegex(verified.GateError, "verification failed"),
        ):
            self.run_promotion()
        land.assert_not_called()
        git.assert_any_call("push", "origin", "--delete", promotion.BRANCH_PREFIX + head)

    def test_successful_verification_of_another_sha_does_not_land(self):
        head, wrong_head = "d" * 40, "e" * 40
        branch = promotion.BRANCH_PREFIX + head
        wrong_run = {
            "status": "completed", "conclusion": "success", "head_sha": wrong_head,
            "head_branch": branch, "path": ".github/workflows/verify-release.yml",
            "event": "workflow_dispatch", "repository": {"full_name": promotion.REPOSITORY},
            "head_repository": {"full_name": promotion.REPOSITORY},
        }
        with (
            patch.object(promotion, "git", return_value="a" * 40),
            patch.object(promotion, "prepare", return_value=head),
            patch.object(verified, "api", side_effect=[{"workflow_runs": [{"id": 101}]}, wrong_run]) as api,
            patch.object(promotion, "land") as land,
            self.assertRaisesRegex(verified.GateError, "workflow_run_identity_mismatch"),
        ):
            self.run_promotion()
        self.assertIn(f"head_sha={head}", api.call_args_list[0].args)
        self.assertEqual(api.call_args_list[1], call("actions/runs/101"))
        land.assert_not_called()

    def test_only_generation_child_defers_completeness_regressions(self):
        skip = "REGISTRY_TEST_SKIP_COMPLETENESS_REGRESSION"
        with (
            patch.dict(promotion.os.environ, {skip: "0"}),
            patch.object(promotion, "git", return_value=""),
            patch.object(promotion.subprocess, "run") as run,
        ):
            self.assertIsNone(promotion.prepare("a" * 40, 99, "f" * 40, 1, "c" * 64, Path("/artifact"), Path("/datapan")))
            self.assertEqual(promotion.os.environ[skip], "0")
        self.assertEqual(run.call_args.args[0][1:4], ["-I", "-B", "scripts/apply-runtime-freshness-import.py"])
        self.assertIn("--producer-bundle", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["env"][skip], "1")
        self.assertTrue(run.call_args.kwargs["check"])

    def test_shared_land_rejects_divergent_real_remote_without_force(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bare = root / "remote.git"
            work = root / "local"
            subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)

            def git(*args, **kwargs):
                return subprocess.check_output(["git", *args], cwd=work, text=True)

            git("config", "user.email", "test@example.test")
            git("config", "user.name", "Test")
            git("remote", "add", "origin", str(bare))
            git("commit", "--allow-empty", "-m", "base")
            base = git("rev-parse", "HEAD").strip()
            git("commit", "--allow-empty", "-m", "advanced main")
            moved = git("rev-parse", "HEAD").strip()
            git("push", "origin", "HEAD:refs/heads/main")
            git("checkout", "--detach", base)
            git("commit", "--allow-empty", "-m", "candidate")
            candidate = git("rev-parse", "HEAD").strip()
            with patch.object(verified, "git", side_effect=git):
                self.assertFalse(promotion.land(base, candidate))
                self.assertEqual(verified.remote_tip(), moved)
