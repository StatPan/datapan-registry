from __future__ import annotations

import importlib.util
import hashlib
import json
import pathlib
import subprocess
import tempfile
import unittest
import zipfile
from unittest import mock


SCRIPT = pathlib.Path(__file__).parents[1] / "scripts" / "apply-runtime-freshness-import.py"
SPEC = importlib.util.spec_from_file_location("apply_runtime_freshness_import", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ApplyRuntimeFreshnessImportTest(unittest.TestCase):
    def test_execute_can_force_lfs_smudge_off(self) -> None:
        with mock.patch.object(MODULE.subprocess, "run") as runner:
            runner.return_value.stdout = ""
            MODULE.execute(["git", "status"], cwd=pathlib.Path.cwd(), env={"GIT_LFS_SKIP_SMUDGE": "1"})
        self.assertEqual(runner.call_args.kwargs["env"]["GIT_LFS_SKIP_SMUDGE"], "1")

    def fixture(self, root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
        report, receipt = root / "report.json", root / "receipt.json"
        report.write_text('{"results": []}\n', encoding="utf-8")
        receipt.write_text(json.dumps({"run_id": "run-1"}) + "\n", encoding="utf-8")
        return report, receipt

    @staticmethod
    def producer() -> dict[str, str]:
        return {
            "repository": "StatPan/datapan-registry",
            "revision": "a" * 40,
            "run_id": "run-1",
            "run_url": "https://github.com/StatPan/datapan-registry/actions/runs/run-1",
        }

    @staticmethod
    def copy_admission_schema(worktree: pathlib.Path) -> None:
        target = worktree / "schemas/datapan.runtime-freshness-import-admission.v1.schema.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        source = pathlib.Path(__file__).parents[1] / "schemas/datapan.runtime-freshness-import-admission.v1.schema.json"
        target.write_bytes(source.read_bytes())

    def test_reviewed_reproof_allowlist_matches_exact_tracked_bytes(self) -> None:
        from runtime_freshness_historical_import import PROOF_DIR, PROOF_SHA256

        self.assertEqual(len(PROOF_SHA256), 21)
        for run_id, expected in PROOF_SHA256.items():
            with self.subTest(run_id=run_id):
                record = PROOF_DIR / f"{run_id}.json"
                self.assertEqual(hashlib.sha256(record.read_bytes()).hexdigest(), expected)
                self.assertEqual(json.loads(record.read_bytes())["producer"]["run_id"], run_id)

    def test_archive_identity_and_original_bytes_checked_before_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            report, receipt = self.fixture(root)
            run_id = "44854364305"
            receipt.write_text(json.dumps({"run_id": run_id}) + "\n", encoding="utf-8")
            producer = {**self.producer(), "run_id": run_id,
                        "run_url": f"https://github.com/StatPan/datapan-registry/actions/runs/{run_id}"}
            bundle = root / "inputs"
            bundle.mkdir()
            (bundle / "producer.json").write_text(json.dumps({
                "id": int(run_id), "head_sha": producer["revision"], "run_attempt": 1, "event": "schedule",
            }), encoding="utf-8")
            with zipfile.ZipFile(bundle / "receipt.zip", "w") as archive:
                archive.write(report, "verification.json")
                archive.write(receipt, "run-receipt.json")
            digest = hashlib.sha256((bundle / "receipt.zip").read_bytes()).hexdigest()
            (bundle / "meta").write_text(f"42\tsha256:{digest}\n", encoding="ascii")
            proof_identity = {"artifact_sha256": digest, "run_attempt": 1}
            args = (root, report, receipt, "datapan", pathlib.Path(f"reports/runtime-freshness-imports/{run_id}.json"),
                    pathlib.Path(f"reports/runtime-freshness-import-admissions/{run_id}.json"))
            with mock.patch.object(MODULE, "require_clean"), mock.patch.object(MODULE, "execute") as execute:
                for actual, identity, evidence, message in (
                    (producer, proof_identity, None, "historical_producer_evidence_missing"),
                    ({**producer, "revision": "b" * 40}, proof_identity, bundle, "producer_archive_identity_mismatch"),
                    (producer, {**proof_identity, "run_attempt": 2}, bundle, "producer_archive_identity_mismatch"),
                    (producer, {**proof_identity, "artifact_sha256": "0" * 64}, bundle, "producer_archive_digest_mismatch"),
                    (producer, proof_identity, bundle, "historical_reproof_rejected"),
                ):
                    with self.subTest(message=message), self.assertRaisesRegex(ValueError, f"^{message}$"):
                        MODULE.apply_transaction(*args, actual, identity, evidence)
                receipt.write_bytes(receipt.read_bytes() + b" ")
                with self.assertRaisesRegex(ValueError, "^producer_archive_members_invalid$"):
                    MODULE.apply_transaction(*args, producer, proof_identity, bundle)
            execute.assert_not_called()

    def test_historical_replay_binds_actual_first_introducing_parent(self) -> None:
        from runtime_freshness_import_proof import path_for, proof_for

        with tempfile.TemporaryDirectory() as name:
            root = pathlib.Path(name)

            def git(*args):
                return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", *args],
                                               cwd=root, text=True, stderr=subprocess.DEVNULL).strip()

            git("init", "-q")
            git("config", "user.email", "offline@example.invalid")
            git("config", "user.name", "Offline test")
            git("commit", "--allow-empty", "-m", "base")
            base = git("rev-parse", "HEAD")
            run_id = "44854364305"
            proof = path_for(run_id)
            admission = pathlib.Path(f"reports/runtime-freshness-import-admissions/{run_id}.json")
            import_receipt = pathlib.Path(f"reports/runtime-freshness-imports/{run_id}.json")
            raw_admission = json.dumps({"run_id": run_id, "producer": {"revision": "f" * 40},
                "inputs": {"run_receipt_sha256": "a" * 64, "sanitized_report_sha256": "b" * 64}}).encode()
            raw_receipt = b"{}\n"
            identity = {"artifact_sha256": "c" * 64, "run_attempt": 1}
            for path, raw in ((admission, raw_admission), (import_receipt, raw_receipt)):
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_bytes(raw)
            proof_file = root / proof
            proof_file.parent.mkdir(parents=True)

            def write_proof(asserted_base):
                proof_file.write_text(json.dumps(proof_for(raw_admission, raw_receipt,
                                                          base_sha=asserted_base, **identity)), encoding="utf-8")

            def check():
                MODULE.validate_historical_replay_proof(root, run_id, admission, import_receipt, identity)

            write_proof(base)
            git("add", ".")
            git("commit", "-m", "legitimate fast-forward introduction")
            git("commit", "--allow-empty", "-m", "later main head")
            check()
            write_proof("0" * 40)
            git("add", proof.as_posix())
            git("commit", "-m", "later forged proof base")
            with self.assertRaisesRegex(ValueError, "^historical_replay_proof_rejected$"):
                check()
            with tempfile.TemporaryDirectory() as shallow:
                git("clone", "--depth", "1", root.as_uri(), shallow)
                with self.assertRaisesRegex(ValueError, "^historical_replay_proof_rejected$"):
                    MODULE.validate_historical_replay_proof(pathlib.Path(shallow), run_id, admission,
                                                           import_receipt, identity)

            git("checkout", "--detach", base)
            for path, raw in ((admission, raw_admission), (import_receipt, raw_receipt)):
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_bytes(raw)
            proof_file.parent.mkdir(parents=True, exist_ok=True)
            write_proof("0" * 40)
            git("add", ".")
            git("commit", "-m", "forged at first introduction")
            with self.assertRaisesRegex(ValueError, "^historical_replay_proof_rejected$"):
                check()

    def test_new_historical_admission_requires_absent_paths_and_complete_history(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            directory = pathlib.Path(name)
            root = directory / "repo"
            root.mkdir()
            run_id = "44854364305"
            receipt = pathlib.Path(f"reports/runtime-freshness-imports/{run_id}.json")
            admission = pathlib.Path(f"reports/runtime-freshness-import-admissions/{run_id}.json")
            paths = MODULE.historical_paths(run_id, admission, receipt)
            producer = {**self.producer(), "run_id": run_id}
            raw_report, raw_receipt = self.fixture(directory)

            def git(*args, cwd=root):
                return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", *args],
                                               cwd=cwd, text=True, stderr=subprocess.DEVNULL).strip()

            git("init", "-q")
            git("config", "user.email", "offline@example.invalid")
            git("config", "user.name", "Offline test")
            git("commit", "--allow-empty", "-m", "base")
            git("commit", "--allow-empty", "-m", "later main")

            def check(target, expected_pipeline_calls):
                base = git("rev-parse", "HEAD", cwd=target)
                class PipelineReached(Exception):
                    pass
                with (mock.patch.object(MODULE, "snapshot_bundle"),
                      mock.patch.object(MODULE, "validate_archive", return_value=(raw_report, raw_receipt)),
                      mock.patch.object(MODULE.runpy, "run_path", return_value={"validate_input": lambda *args: None}),
                      mock.patch.object(MODULE, "run_pipeline", side_effect=PipelineReached) as pipeline):
                    error = PipelineReached if expected_pipeline_calls else ValueError
                    with self.assertRaises(error) as caught:
                        MODULE.apply_transaction(target, raw_report, raw_receipt, "datapan", receipt,
                                                 admission, producer, {"base_sha": base}, directory)
                    if not expected_pipeline_calls:
                        self.assertEqual(str(caught.exception), "historical_admission_history_rejected")
                    self.assertEqual(pipeline.call_count, expected_pipeline_calls)

            check(root, 1)  # Genuine first admission can proceed to the normal pipeline.
            shallow = directory / "shallow"
            git("clone", "--depth", "1", root.as_uri(), str(shallow))
            check(shallow, 0)
            for path in paths:
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text("{}\n", encoding="utf-8")
            git("add", paths[0].as_posix())
            (root / receipt).unlink()
            (root / admission).unlink()
            git("commit", "-m", "partial evidence only")
            check(root, 0)
            for path in (receipt, admission):
                (root / path).write_text("{}\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "previous admission")
            git("rm", *(path.as_posix() for path in paths))
            git("commit", "-m", "removed prior evidence")
            check(root, 0)
            with self.assertRaisesRegex(ValueError, "^historical_admission_paths_invalid$"):
                MODULE.historical_paths(run_id, pathlib.Path("reports/alternate.json"), receipt)

    def test_pipeline_only_runs_the_checked_fixed_point_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            report, receipt = self.fixture(root)
            pointer = root / "data/data-go-kr.registry.json"
            pointer.parent.mkdir()
            pointer.write_bytes(b"pointer")
            with mock.patch.object(MODULE, "execute") as execute, mock.patch.object(MODULE, "load", return_value={}):
                MODULE.run_pipeline(root, report, receipt, "datapan", pathlib.Path("reports/import.json"),
                                    pathlib.Path("reports/admission.json"), self.producer())
            ledger_calls = [call.args[0][2:] for call in execute.call_args_list
                            if call.args[0][1] == "scripts/refresh-release-ledger-evidence.py"]
            self.assertEqual(ledger_calls, [["--write"]])

    def test_pipeline_failure_never_applies_patch_to_original(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            report, receipt = self.fixture(root)
            commands: list[list[str]] = []

            def fake_execute(command, **kwargs):
                commands.append(command)
                return ""

            with mock.patch.object(MODULE, "require_clean"), mock.patch.object(MODULE, "execute", side_effect=fake_execute), mock.patch.object(MODULE, "run_pipeline", side_effect=RuntimeError("generation failed")):
                with self.assertRaisesRegex(RuntimeError, "generation failed"):
                    MODULE.apply_transaction(
                        root,
                        report,
                        receipt,
                        "datapan",
                        pathlib.Path("reports/import.json"),
                        pathlib.Path("reports/runtime-freshness-import-admissions/run-1.json"),
                        self.producer(),
                    )
            self.assertFalse(any(command[:2] == ["git", "apply"] for command in commands))

    def test_success_checks_patch_before_single_apply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            report, receipt = self.fixture(root)
            commands: list[list[str]] = []

            def fake_execute(command, **kwargs):
                commands.append(command)
                if command[:3] == ["git", "diff", "--binary"]:
                    return "diff --git a/a b/a\n"
                if command[:3] == ["git", "diff", "--name-only"]:
                    return "reports/import.json\nreports/runtime-freshness-import-admissions/run-1.json\n"
                return ""

            def fake_pipeline(worktree, report, receipt, datapan, import_receipt, admission, producer):
                path = worktree / admission
                path.parent.mkdir(parents=True)
                path.write_text("{}\n", encoding="utf-8")
                return {"selected_new_results": 1}

            with mock.patch.object(MODULE, "require_clean"), mock.patch.object(MODULE, "execute", side_effect=fake_execute), mock.patch.object(MODULE, "run_pipeline", side_effect=fake_pipeline):
                result = MODULE.apply_transaction(
                    root,
                    report,
                    receipt,
                    "datapan",
                    pathlib.Path("reports/import.json"),
                    pathlib.Path("reports/runtime-freshness-import-admissions/run-1.json"),
                    self.producer(),
                )
            apply_commands = [command for command in commands if command[:2] == ["git", "apply"]]
            self.assertEqual(len(apply_commands), 2)
            self.assertIn("--check", apply_commands[0])
            self.assertNotIn("--check", apply_commands[1])
            self.assertEqual(result["changed_files"], [
                "reports/import.json",
                "reports/runtime-freshness-import-admissions/run-1.json",
            ])
            self.assertEqual(result["outcome"], "imported")

    def test_exact_replay_short_circuits_without_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            report, receipt = self.fixture(root)
            worktree = root / "worktree"
            self.copy_admission_schema(worktree)
            admission = pathlib.Path("reports/runtime-freshness-import-admissions/run-1.json")
            import_receipt = pathlib.Path("reports/import.json")
            (worktree / admission).parent.mkdir(parents=True)
            (worktree / import_receipt).parent.mkdir(parents=True, exist_ok=True)
            (worktree / import_receipt).write_text('{"run_id":"run-1"}\n', encoding="utf-8")

            zero = {"total": 0, "verified": 0, "failed": 0, "skipped": 0, "unknown": 0}
            value = {
                "schema_version": "datapan.runtime-freshness-import-admission.v1",
                "admitted_at": "2026-09-22T00:00:00Z",
                "run_id": "run-1",
                "outcome": "no_change",
                "producer": self.producer(),
                "inputs": {
                    "sanitized_report_sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
                    "run_receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
                    "import_receipt": {
                        "path": import_receipt.as_posix(),
                        "sha256": hashlib.sha256((worktree / import_receipt).read_bytes()).hexdigest(),
                    },
                    "planned_identity_set": {"count": 0, "sha256": "0" * 64},
                },
                "arithmetic": {
                    "before": zero,
                    "selected": zero,
                    "after": zero,
                    "selected_new_results": 0,
                },
                "selected_identity_set": {"count": 0, "sha256": "0" * 64},
            }
            (worktree / admission).write_text(json.dumps(value) + "\n", encoding="utf-8")
            self.assertEqual(
                MODULE.validate_replay(
                    worktree=worktree,
                    report=report,
                    run_receipt=receipt,
                    import_receipt=import_receipt,
                    admission=admission,
                    producer=self.producer(),
                )["outcome"],
                "no_change",
            )

            # Rehashing the final manifest must not repair a drifted admitted
            # receipt or let replay silently short-circuit.
            (worktree / import_receipt).write_text('{"run_id":"run-X"}\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "existing admission import receipt digest is stale"):
                MODULE.validate_replay(
                    worktree=worktree,
                    report=report,
                    run_receipt=receipt,
                    import_receipt=import_receipt,
                    admission=admission,
                    producer=self.producer(),
                )

    def test_run_id_reuse_with_different_artifact_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            report, receipt = self.fixture(root)
            worktree = root / "worktree"
            self.copy_admission_schema(worktree)
            admission = pathlib.Path("reports/runtime-freshness-import-admissions/run-1.json")
            import_receipt = pathlib.Path("reports/import.json")
            (worktree / admission).parent.mkdir(parents=True)
            (worktree / import_receipt).parent.mkdir(parents=True, exist_ok=True)
            (worktree / import_receipt).write_text("{}\n", encoding="utf-8")
            zero = {"total": 0, "verified": 0, "failed": 0, "skipped": 0, "unknown": 0}
            one = {"total": 1, "verified": 0, "failed": 1, "skipped": 0, "unknown": 0}
            value = {
                "schema_version": "datapan.runtime-freshness-import-admission.v1",
                "admitted_at": "2026-09-22T00:00:00Z",
                "run_id": "run-1",
                "outcome": "imported",
                "producer": self.producer(),
                "inputs": {
                    "sanitized_report_sha256": "0" * 64,
                    "run_receipt_sha256": "0" * 64,
                    "import_receipt": {"path": import_receipt.as_posix(), "sha256": "0" * 64},
                    "planned_identity_set": {"count": 1, "sha256": "0" * 64},
                },
                "arithmetic": {
                    "before": zero,
                    "selected": one,
                    "after": one,
                    "selected_new_results": 1,
                },
                "selected_identity_set": {"count": 1, "sha256": "0" * 64},
            }
            (worktree / admission).write_text(json.dumps(value) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "different artifact bytes"):
                MODULE.validate_replay(
                    worktree=worktree,
                    report=report,
                    run_receipt=receipt,
                    import_receipt=import_receipt,
                    admission=admission,
                    producer=self.producer(),
                )


if __name__ == "__main__":
    unittest.main()
