"""Unit tests for scripts/run-parallel-unittest.py."""

from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "scripts" / "run-parallel-unittest.py"

SPEC = importlib.util.spec_from_file_location("run_parallel_unittest", RUNNER_PATH)
assert SPEC and SPEC.loader
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class TestRunParallelUnittest(unittest.TestCase):
    def test_partition_groups_keeps_setup_class_groups_atomic_and_balanced(self) -> None:
        groups = [["cls.a", "cls.b", "cls.c"], ["t1"], ["t2"], ["t3"], ["t4"]]
        shards = runner.partition_groups(groups, workers=2)
        self.assertEqual(len(shards), 2)
        self.assertEqual(sum(len(s) for s in shards), 7)
        # All three members of the atomic setUpClass group must land in the same shard
        containing = [s for s in shards if "cls.a" in s]
        self.assertEqual(len(containing), 1)
        self.assertIn("cls.b", containing[0])
        self.assertIn("cls.c", containing[0])

    def test_parallel_runner_passes_all_passing_tests_and_preserves_setup_class_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            (tmp / "test_ok_fixture.py").write_text(
                """import pathlib, unittest

class WithFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        p = pathlib.Path("setup_count.txt")
        p.write_text(p.read_text() + "x" if p.exists() else "x")

    def test_one(self): self.assertTrue(True)
    def test_two(self): self.assertTrue(True)

class Standalone(unittest.TestCase):
    def test_a(self): self.assertEqual(1 + 1, 2)
    def test_b(self): self.assertEqual(2 + 2, 4)
    def test_c(self): self.assertEqual(3 + 3, 6)
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(RUNNER_PATH), "--workers", "2", "test_ok_fixture.py"],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("OK run-parallel-unittest: 5 tests", proc.stdout)
            # WithFixture.setUpClass must execute exactly once
            self.assertEqual((tmp / "setup_count.txt").read_text(encoding="utf-8"), "x")

    def test_parallel_runner_fails_closed_on_failing_test_and_empty_module(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            (tmp / "test_fail_fixture.py").write_text(
                """import unittest
class Failing(unittest.TestCase):
    def test_pass(self): self.assertTrue(True)
    def test_boom(self): self.assertEqual(1, 2)
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(RUNNER_PATH), "--workers", "2", "test_fail_fixture.py"],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("AssertionError: 1 != 2", proc.stderr)

            (tmp / "test_empty_fixture.py").write_text("X = 1\n", encoding="utf-8")
            empty_proc = subprocess.run(
                [sys.executable, str(RUNNER_PATH), "--workers", "2", "test_empty_fixture.py"],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(empty_proc.returncode, 0)
            self.assertIn("discovered 0 tests", empty_proc.stderr)


if __name__ == "__main__":
    unittest.main()
