from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import tempfile
import sys
import unittest
from unittest import mock

MODULE_PATH = pathlib.Path(__file__).parents[1] / "scripts/refresh-release-ledger-evidence.py"
SPEC = importlib.util.spec_from_file_location("refresh_release_ledger_evidence", MODULE_PATH)
assert SPEC and SPEC.loader
refresh = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = refresh
with mock.patch.object(sys, "path", [str(MODULE_PATH.parent), *sys.path]):
    SPEC.loader.exec_module(refresh)
    from release_generator_inventory import expand_write_commands


class RefreshWriteOrderTests(unittest.TestCase):
    def test_manifest_barriers_precede_checksum_consumers(self) -> None:
        scripts = [pathlib.Path(command.argv[1]).stem for command in expand_write_commands(refresh.WRITE_COMMANDS)]
        sync = "sync-release-manifest-artifacts"
        compatibility = "generate-release-consumer-compatibility"
        first_compat = scripts.index(compatibility)
        final_compat = len(scripts) - 1 - scripts[::-1].index(compatibility)

        def bound_before(producer: str, consumer_index: int) -> None:
            self.assertIn(sync, scripts[scripts.index(producer) + 1 : consumer_index])

        impact = scripts.index("generate-impact-plan-rollup")
        bound_before("generate-source-report-inventory", impact)
        bound_before("generate-error-action-routing-rollup", impact)
        self.assertLess(impact, scripts.index("generate-source-runtime-remediation-map"))
        footprint = scripts.index("generate-release-distribution-footprint")
        bound_before("generate-source-runtime-remediation-map", footprint)
        bound_before("generate-release-distribution-footprint", first_compat)
        bound_before("generate-release-shard-consumer-proof", first_compat)
        acceptance = "generate-credential-runtime-manual-review-acceptance"
        self.assertLess(first_compat, scripts.index(acceptance))
        bound_before(acceptance, final_compat)
        assembly = scripts.index("generate-release-assembly-receipt")
        self.assertIn(sync, scripts[final_compat + 1 : assembly])
        bound_before("generate-release-goal-operating-contract", assembly)
        bound_before("generate-release-assembly-receipt", scripts.index("generate-health-runtime-observation-plan"))
        bound_before("generate-health-runtime-observation-plan", scripts.index("generate-release-version-decision"))
        bound_before("generate-release-version-decision", scripts.index("generate-regional-baseline-source-provenance"))

    def test_changed_upstream_evidence_requires_a_manifest_sync_before_impact(self) -> None:
        scripts = MODULE_PATH.parent
        impact_script = scripts / "generate-impact-plan-rollup.py"
        sync_script = scripts / "sync-release-manifest-artifacts.py"
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            paths = ("reports/error-action-routing-rollup.json", "reports/source-report-inventory.json")
            (root / "reports").mkdir()
            original = b"{}\n"
            artifacts = []
            for path, kind in zip(paths, ("error_action_routing_rollup", "source_report_inventory"), strict=True):
                (root / path).write_bytes(original)
                artifacts.append({"path": path, "kind": kind, "bytes": len(original),
                                  "sha256": hashlib.sha256(original).hexdigest()})
            (root / "manifest.json").write_text(json.dumps({"artifacts": artifacts}), encoding="utf-8")
            # Same size: verifying file lengths alone must not admit drift.
            (root / paths[1]).write_bytes(b"[]\n")
            impact = (sys.executable, "-c", "import pathlib, runpy, sys; "
                      "runpy.run_path(sys.argv[1])['release_evidence_inputs'](pathlib.Path('manifest.json'))",
                      str(impact_script))
            stale = subprocess.run(impact, cwd=root, capture_output=True, text=True)
            self.assertNotEqual(stale.returncode, 0)
            self.assertIn("source-report-inventory.json: manifest sha256 expected", stale.stderr)
            subprocess.run((sys.executable, str(sync_script), "--write"), cwd=root, check=True, capture_output=True)
            subprocess.run(impact, cwd=root, check=True, capture_output=True)


    def test_dependent_replay_settles_changes_without_rerunning_upstream(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = pathlib.Path(directory) / "manifest.json"
            state.write_bytes(b"old manifest")

            def write_dependent(commands):
                self.assertEqual(commands, refresh.DEPENDENT_WRITE_COMMANDS)
                state.write_bytes(b"new manifest")
                return True

            with (mock.patch.object(refresh, "DEPENDENT_OUTPUTS", (state,)),
                  mock.patch.object(refresh, "run_commands", side_effect=write_dependent) as run):
                self.assertEqual(refresh.refresh_dependent_evidence(), 2)
                self.assertEqual(run.call_count, 2)

    def test_dependent_replay_fails_closed_on_persistent_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = pathlib.Path(directory) / "manifest.json"
            state.write_bytes(b"a")

            def oscillate(_commands):
                state.write_bytes(b"a" if state.read_bytes() == b"b" else b"b")
                return True

            with (mock.patch.object(refresh, "DEPENDENT_OUTPUTS", (state,)),
                  mock.patch.object(refresh, "run_commands", side_effect=oscillate) as run,
                  self.assertRaisesRegex(refresh.ConvergenceError, "dependent evidence did not converge")):
                refresh.refresh_dependent_evidence()
            self.assertEqual(run.call_count, refresh.DEPENDENT_MAX_ROUNDS)


class RefreshSelectorTests(unittest.TestCase):
    def test_default_inventory_keeps_artifact_checks_before_regression(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            selected = refresh.selected_check_commands()
        self.assertEqual(selected, refresh.CHECK_COMMANDS)
        self.assertEqual(selected[:-1], refresh.ARTIFACT_CHECK_COMMANDS)
        self.assertEqual(selected[0].label, "python3 scripts/sync-release-schema-artifacts.py --check")
        self.assertEqual(selected[-2].label, "python3 scripts/generate-release-assembly-receipt.py --check")
        self.assertEqual(selected.count(refresh.COMPLETENESS_REGRESSION_COMMAND), 1)
        self.assertEqual(selected[-1], refresh.COMPLETENESS_REGRESSION_COMMAND)

    def test_only_literal_one_skips_regression_without_removing_artifact_checks(self) -> None:
        for value in ("1", "0", "", "true", "TRUE", "yes"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {refresh.COMPLETENESS_REGRESSION_SKIP_ENV: value}, clear=True):
                expected = refresh.ARTIFACT_CHECK_COMMANDS if value == "1" else refresh.CHECK_COMMANDS
                self.assertEqual(refresh.selected_check_commands(), expected)


class RefreshGateTests(unittest.TestCase):
    def run_gate(self, *, mode, workers, artifact_failures=0, regression_rc=0, skip=False):
        """Run the CLI with stubbed subprocesses, preserving its real control flow."""
        artifact_argv = [command.argv for command in refresh.ARTIFACT_CHECK_COMMANDS]
        regression_argv = refresh.COMPLETENESS_REGRESSION_COMMAND.argv
        if workers > 1:
            regression_argv = (
                sys.executable, "scripts/run-parallel-unittest.py", "--workers", str(workers), *regression_argv[3:]
            )
        artifact_pass = 0
        calls = []

        def fake_write(commands):
            nonlocal artifact_pass
            self.assertEqual(commands, refresh.WRITE_COMMANDS)
            artifact_pass += 1
            calls.append("write")
            return True

        def fake_run(argv, *, check):
            self.assertFalse(check)
            calls.append(argv)
            if argv == regression_argv:
                rc = regression_rc
            else:
                self.assertIn(argv, artifact_argv)
                should_fail = argv == artifact_argv[0] and max(1, artifact_pass) <= artifact_failures
                rc = 9 if should_fail else 0
            return subprocess.CompletedProcess(argv, rc)

        env = {refresh.PARALLEL_WORKERS_ENV: str(workers)}
        if skip:
            env[refresh.COMPLETENESS_REGRESSION_SKIP_ENV] = "1"
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(sys, "argv", [str(MODULE_PATH), mode, "--max-iterations", "2"]),
            mock.patch.object(refresh, "run_commands", side_effect=fake_write),
            mock.patch.object(refresh.subprocess, "run", side_effect=fake_run),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            status = refresh.main()
        return status, calls, artifact_argv, regression_argv, stdout.getvalue(), stderr.getvalue()

    def test_write_runs_regression_once_after_all_artifact_checks_converge(self) -> None:
        for workers in (1, 4):
            with self.subTest(workers=workers):
                status, calls, artifacts, regression, stdout, _ = self.run_gate(
                    mode="--write", workers=workers, artifact_failures=1
                )
                self.assertEqual(status, 0)
                first_pass = artifacts[:1] if workers == 1 else artifacts
                second_write = len(first_pass) + 1
                self.assertEqual(calls[0], "write")
                self.assertCountEqual(calls[1:second_write], first_pass)
                self.assertEqual(calls[second_write], "write")
                self.assertCountEqual(calls[second_write + 1:-1], artifacts)
                self.assertEqual(calls[-1], regression)
                self.assertIn("ok release ledger evidence fixed point (iterations=2)", stdout)

    def test_artifact_failure_never_runs_regression_in_either_mode(self) -> None:
        for workers in (1, 4):
            for mode in ("--check", "--write"):
                for skip in (False, True):
                    with self.subTest(workers=workers, mode=mode, skip=skip):
                        status, calls, artifacts, _, _, stderr = self.run_gate(
                            mode=mode, workers=workers, artifact_failures=2, skip=skip
                        )
                        self.assertEqual(status, 1)
                        artifact_pass = artifacts[:1] if workers == 1 else artifacts
                        expected = artifact_pass if mode == "--check" else ["write", *artifact_pass] * 2
                        self.assertCountEqual(calls, expected)
                        message = "evidence is stale" if mode == "--check" else "did not converge after 2"
                        self.assertIn(message, stderr)

    def test_regression_failure_is_terminal_and_never_triggers_a_rewrite(self) -> None:
        for workers in (1, 4):
            for mode in ("--check", "--write"):
                with self.subTest(workers=workers, mode=mode):
                    status, calls, artifacts, regression, _, stderr = self.run_gate(
                        mode=mode, workers=workers, regression_rc=7
                    )
                    self.assertEqual(status, 1)
                    if mode == "--write":
                        self.assertEqual(calls.pop(0), "write")
                    self.assertEqual(calls[-1], regression)
                    self.assertCountEqual(calls[:-1], artifacts)
                    self.assertIn("non-zero exit status 7", stderr)

    def test_skip_still_checks_all_artifacts_in_both_modes(self) -> None:
        for workers in (1, 4):
            for mode in ("--check", "--write"):
                with self.subTest(workers=workers, mode=mode):
                    status, calls, artifacts, _, _, _ = self.run_gate(mode=mode, workers=workers, skip=True)
                    self.assertEqual(status, 0)
                    if mode == "--write":
                        self.assertEqual(calls.pop(0), "write")
                    self.assertCountEqual(calls, artifacts)


if __name__ == "__main__":
    unittest.main()
