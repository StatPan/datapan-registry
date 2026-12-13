from __future__ import annotations

import importlib.util
import io
import os
import pathlib
import subprocess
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
