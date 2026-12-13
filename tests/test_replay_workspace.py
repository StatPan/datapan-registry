from __future__ import annotations

import ast
import os
import pathlib
import runpy
import selectors
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
with mock.patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import replay_workspace as replay


WORKER = r"""
import pathlib, sys
import replay_workspace as replay

replay._slot_directory = lambda: pathlib.Path(sys.argv[1])
with replay.replay_workspace(prefix="outer-") as outer:
    with replay.replay_workspace(prefix="nested-") as nested:
        print(outer, nested, flush=True)
        sys.stdin.readline()
"""

INTERRUPTED_FIXTURE = r"""
import pathlib, signal, sys, unittest
import replay_workspace as replay

replay._slot_directory = lambda: pathlib.Path(sys.argv[1])
# A caller's non-raising handler must not leave the isolated child alive.
signal.signal(signal.SIGTERM, lambda *_: None)
class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = replay.enter_fixture(cls.addClassCleanup, replay.replay_workspace(prefix="cancel-"))
        # A tiny child and grandchild; the latter holds a lock so the caller
        # can verify that interruption stops more than just the direct child.
        grandchild = ('import fcntl, signal, sys; '
                      'file = open(sys.argv[1], "a"); fcntl.flock(file, fcntl.LOCK_EX); '
                      'print(sys.argv[2], flush=True); signal.pause()')
        child = 'import subprocess, sys; subprocess.run(sys.argv[1:], check=True)'
        replay.run_replay([sys.executable, '-c', child, sys.executable, '-c', grandchild,
                           sys.argv[2], str(scratch)])

    def test_unused(self):
        raise AssertionError('should never run')

try:
    unittest.main(argv=[sys.argv[0]])
except replay.ReplayInterrupted as exc:
    sys.exit(128 + exc.signum)
"""


class ReplayWorkspaceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.slots = self.root / "slots"
        self.foreign = self.root / "other-owner"
        self.foreign.mkdir()
        (self.foreign / "keep").touch()
        self.enterContext(mock.patch.object(replay, "_slot_directory", return_value=self.slots))
        self.enterContext(mock.patch.dict(os.environ, CI="", GITHUB_ACTIONS=""))
        self.addCleanup(lambda: self.assertTrue((self.foreign / "keep").is_file()))

    def start(self, source: str, worktree: str, *args: pathlib.Path) -> subprocess.Popen:
        cwd = self.root / worktree
        cwd.mkdir()
        scratch = cwd / "scratch"
        scratch.mkdir()
        child = subprocess.Popen(
            [sys.executable, "-c", source, str(self.slots), *map(str, args)], cwd=cwd,
            env={**os.environ, "PYTHONPATH": str(ROOT / "scripts"), "TMPDIR": str(scratch)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.collect, child)
        return child

    @staticmethod
    def collect(child: subprocess.Popen) -> None:
        if child.poll() is None:
            child.terminate()
        try:
            child.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate(timeout=5)

    def line(self, stream) -> str:
        with selectors.DefaultSelector() as selector:
            selector.register(stream, selectors.EVENT_READ)
            self.assertTrue(selector.select(timeout=10), "timed out waiting for replay handshake")
            line = stream.readline().strip()
            self.assertTrue(line, "worker closed its stream before the handshake")
            return line

    @unittest.skipIf(replay.fcntl is None, "requires POSIX flock")
    def test_third_worktree_waits_before_allocating_then_resumes(self) -> None:
        one = self.start(WORKER, "worktree-one")
        first_paths = list(map(pathlib.Path, self.line(one.stdout).split()))
        two = self.start(WORKER, "worktree-two")
        second_paths = list(map(pathlib.Path, self.line(two.stdout).split()))
        three = self.start(WORKER, "worktree-three")
        self.assertIn("Waiting for a local Registry replay slot", self.line(three.stderr))
        self.assertEqual(list((self.root / "worktree-three" / "scratch").iterdir()), [])

        one.stdin.write("release\n")
        one.stdin.flush()
        third_paths = list(map(pathlib.Path, self.line(three.stdout).split()))
        self.assertEqual(one.wait(timeout=5), 0)
        self.assertTrue(all(not path.exists() for path in first_paths))
        self.assertTrue(all(path.is_dir() for path in second_paths + third_paths))
        for child in (two, three):
            child.stdin.write("release\n")
            child.stdin.flush()
            self.assertEqual(child.wait(timeout=5), 0)
        self.assertTrue(all(not path.exists() for path in second_paths + third_paths))

    def test_failed_child_releases_workspace(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            with replay.replay_workspace(prefix="failure-", dir=self.root) as scratch:
                replay.run_replay([sys.executable, "-c", "raise SystemExit(23)"], cwd=scratch, check=True)
        self.assertEqual(caught.exception.returncode, 23)
        self.assertFalse(scratch.exists())
        with replay.replay_workspace(prefix="after-", dir=self.root) as recovered:
            self.assertTrue(recovered.is_dir())

    @unittest.skipIf(replay.fcntl is None, "requires POSIX process groups and flock")
    def test_catchable_signals_release_class_fixture_child_group_and_capacity(self) -> None:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum.name):
                witness = self.root / signum.name
                child = self.start(INTERRUPTED_FIXTURE, f"interrupted-{signum.name}", witness)
                scratch = pathlib.Path(self.line(child.stdout))
                self.assertTrue(scratch.is_dir())
                child.send_signal(signum)
                self.assertEqual(child.wait(timeout=5), 128 + signum)
                self.assertFalse(scratch.exists())
                with witness.open() as file:
                    replay.fcntl.flock(file, replay.fcntl.LOCK_EX | replay.fcntl.LOCK_NB)
                # Verify the released slot itself, not just spare capacity.
                with (self.slots / "slot-0.lock").open() as file:
                    replay.fcntl.flock(file, replay.fcntl.LOCK_EX | replay.fcntl.LOCK_NB)
        self.assertEqual(replay._depth, 0)

    @unittest.skipIf(replay.fcntl is None, "requires POSIX process groups and flock")
    def test_command_exit_stops_descendants_before_supervisor_is_reaped(self) -> None:
        witness = self.root / "grandchild.lock"
        grandchild = (
            'import fcntl, signal, sys; '
            'lock = open(sys.argv[1], "a"); fcntl.flock(lock, fcntl.LOCK_EX); '
            'print("ready", flush=True); signal.pause()'
        )
        leader = (
            'import subprocess, sys; child = subprocess.Popen(sys.argv[1:], stdout=subprocess.PIPE); '
            'assert child.stdout.readline() == b"ready\\n"'
        )
        original_kill = os.killpg

        def kill_owned_group(group: int, signum: int) -> None:
            self.assertEqual(os.getpgid(group), group)
            with witness.open() as file, self.assertRaises(BlockingIOError):
                replay.fcntl.flock(file, replay.fcntl.LOCK_EX | replay.fcntl.LOCK_NB)
            original_kill(group, signum)

        with mock.patch.object(os, "killpg", side_effect=kill_owned_group) as kill:
            with replay.replay_workspace(prefix="descendant-", dir=self.root):
                with replay.replay_child([sys.executable, "-c", leader, sys.executable, "-c", grandchild, str(witness)]) as child:
                    self.assertEqual(child.wait(), 0)
            kill.assert_called_once()
        with witness.open() as file:
            # The exiting grandchild may not yet have been scheduled after KILL.
            deadline = time.monotonic() + 5
            while True:
                try:
                    replay.fcntl.flock(file, replay.fcntl.LOCK_EX | replay.fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)

    def test_captured_output_drains_and_status_survives_group_cleanup(self) -> None:
        command = [sys.executable, "-c", "import sys; print('x' * 200000); print('warning', file=sys.stderr); sys.exit(9)"]
        with replay.replay_workspace(prefix="captured-", dir=self.root):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                replay.run_replay(command, capture_output=True, check=True)
            with self.assertRaises(FileNotFoundError):
                replay.run_replay([str(self.root / "missing-command")])
        self.assertEqual(caught.exception.returncode, 9)
        self.assertEqual(caught.exception.stdout, b"x" * 200000 + b"\n")
        self.assertEqual(caught.exception.stderr, b"warning\n")

    def test_completeness_transport_and_argv_wrappers_use_supervision(self) -> None:
        path = ROOT / "tests/test_generate_completeness_proof_rollup.py"
        source = ast.parse(path.read_bytes(), filename=str(path))
        for call in ast.walk(source):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            if not isinstance(call.func.value, ast.Name) or call.func.value.id != "subprocess":
                continue
            if call.func.attr not in {"run", "check_output", "call", "check_call", "Popen"}:
                continue
            argv = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "args"), None)
            self.assertIsInstance(argv, (ast.List, ast.Tuple), f"line {call.lineno}: supervise dynamic argv")
            self.assertIsInstance(argv.elts[0], ast.Constant, f"line {call.lineno}: supervise dynamic executable")
            if argv.elts[0].value != "git":
                continue
            # This timed diagnostic has an explicit read-only allowlist; all
            # other Git wrappers with a dynamic subcommand need supervision.
            if ast.unparse(argv) == "['git', arg, *args]" and any(kw.arg == "timeout" for kw in call.keywords):
                continue
            verb = argv.elts[1]
            self.assertIsInstance(verb, ast.Constant, f"line {call.lineno}: supervise dynamic Git subcommand")
            self.assertNotIn(verb.value, {"clone", "fetch", "checkout", "worktree", "-c"}, f"line {call.lineno}")

    def test_completeness_discovery_keeps_methods_independently_shardable(self) -> None:
        discover = runpy.run_path(str(ROOT / "scripts/run-parallel-unittest.py"))["discover_test_groups"]
        groups = discover([
            "tests/test_generate_completeness_proof_rollup.py",
            "tests/test_completeness_future_observation_chain.py",
        ])
        self.assertGreater(len(groups), 4)
        self.assertTrue(all(len(group) == 1 for group in groups))

    @unittest.skipUnless(os.name == "posix", "requires POSIX signals")
    def test_interrupt_during_allocation_or_removal_is_deferred(self) -> None:
        original = tempfile.TemporaryDirectory
        for phase in ("allocate", "remove"):
            with self.subTest(phase=phase):
                owned = []

                class InterruptingDirectory(original):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        owned.append(pathlib.Path(self.name))
                        if phase == "allocate":
                            signal.raise_signal(signal.SIGTERM)

                    def cleanup(self):
                        if phase == "remove":
                            signal.raise_signal(signal.SIGTERM)
                        super().cleanup()

                with mock.patch.object(tempfile, "TemporaryDirectory", InterruptingDirectory):
                    with self.assertRaises(replay.ReplayInterrupted):
                        with replay.replay_workspace(prefix="interrupted-", dir=self.root):
                            self.assertEqual(phase, "remove")
                self.assertEqual(len(owned), 1)
                self.assertFalse(owned[0].exists())

    def test_ci_and_non_posix_still_clean_owned_scratch(self) -> None:
        with mock.patch.dict(os.environ, CI="true"), replay.replay_workspace(prefix="ci-", dir=self.root) as scratch:
            self.assertTrue(scratch.is_dir())
            self.assertFalse(self.slots.exists())
        self.assertFalse(scratch.exists())
        with mock.patch.object(replay, "fcntl", None), self.assertWarnsRegex(RuntimeWarning, "require POSIX"):
            with replay.replay_workspace(prefix="fallback-", dir=self.root) as scratch:
                self.assertTrue(scratch.is_dir())
        self.assertFalse(scratch.exists())

    def test_class_setup_failure_registers_cleanup_before_work(self) -> None:
        from tests.test_apply_runtime_freshness_import_integration import ApplyRuntimeFreshnessImportIntegrationTest
        from tests.test_completeness_current_release_evaluation import CurrentReleaseEvaluationTest

        def fail(*_args, **_kwargs):
            paths = [p for p in self.root.iterdir() if p.name.startswith(("runtime-import-", "completeness-"))]
            self.assertEqual(len(paths), 1)
            (paths[0] / "setup-in-progress").touch()
            raise OSError("injected setup failure")

        for cls, method, target in (
            (ApplyRuntimeFreshnessImportIntegrationTest, "_create_offline_repo", ApplyRuntimeFreshnessImportIntegrationTest),
            (CurrentReleaseEvaluationTest, "run_replay", sys.modules[CurrentReleaseEvaluationTest.__module__]),
        ):
            with self.subTest(fixture=cls.__name__), mock.patch.object(target, method, side_effect=fail):
                with mock.patch.object(tempfile, "tempdir", str(self.root)):
                    result = unittest.TestResult()
                    unittest.TestSuite([cls()]).run(result)
                self.assertEqual(len(result.errors), 1)
                self.assertIn("injected setup failure", result.errors[0][1])
                self.assertEqual(set(self.root.iterdir()), {self.slots, self.foreign} if replay.fcntl else {self.foreign})
