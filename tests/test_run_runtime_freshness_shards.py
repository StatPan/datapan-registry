from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
SCRIPT = ROOT / "scripts/run-runtime-freshness-shards.py"
SPEC = importlib.util.spec_from_file_location("run_runtime_freshness_shards", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def write(path, value):
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def report(rows):
    return {
        "results": rows, "provider": "data.go.kr", "truncated": False,
        "limit": len(rows), "filtered_count": len(rows), "summary": {
            "total": len(rows), **{status: sum(row["status"] == status for row in rows)
                                   for status in MODULE.STATUSES},
        },
    }


class Clock:
    now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class SupervisorTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(directory)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
        (self.root / "schemas").symlink_to(ROOT / "schemas", target_is_directory=True)
        self.snapshot = {}
        for key, path in (("source_sha256", MODULE.REGISTRY_SOURCE),
                          ("operation_manifest_sha256", MODULE.OPERATION_MANIFEST)):
            input_file = self.root / path
            input_file.parent.mkdir(parents=True, exist_ok=True)
            contents = key.encode()
            input_file.write_bytes(contents)
            self.snapshot[key] = hashlib.sha256(contents).hexdigest()
        self.output = self.base / "output"
        self.merge_binary = self.base / "no-real-cli"
        self.clock = Clock()
        self.enterContext(patch.object(MODULE, "time", self.clock))
        self.enterContext(patch.object(MODULE, "run_step", self.run_step))
        self.calls = []
        self.completed = []
        self.started = []
        self.deadlines = []
        self.plan_mutation = lambda _shard, _plan: None
        self.report_mutation = lambda _shard, _path: None
        self.merge_mutation = lambda _report: None
        self.evidence = lambda _shard: MODULE.ThrottleEvidence(MODULE.StopReason.NONE, False, {"mock-host": 1}, 1)
        self.verify_env = {"MOCK_SENTINEL": "not a credential"}

    def run_shards(self, **overrides):
        arguments = dict(root=self.root, output=self.output, verifier=self, merge_binary=self.merge_binary,
                         rotation_seed=19, batch_size=1, timeout="20s", run_id="123", job_started=90.0,
                         verify_env=self.verify_env)
        MODULE.run_shards(**(arguments | overrides))

    def command(self, registry, verification, scratch, batch_size, timeout):
        self.assertEqual((batch_size, timeout), (1, "20s"))
        return ["fake-verify", str(registry), str(verification)]

    def inspect(self, verification, scratch, exit_code):
        shard = int(scratch.name.split("-")[-1])
        self.calls.append(("inspect", shard))
        self.assertEqual(exit_code, 4 if shard == 2 else 0)
        return self.evidence(shard)

    def run_step(self, argv, *, cwd, env, budget, deadline):
        self.assertEqual(cwd, self.root)
        self.deadlines.append(deadline)
        self.assertLessEqual(deadline, budget.deadline - MODULE.CLEANUP_SECONDS)
        if argv[0] == "fake-verify":
            self.assertEqual(env, self.verify_env)
            registry, destination = map(Path, argv[1:])
            shard = int(registry.parent.name.split("-")[-1])
            self.calls.append(("verify", shard))
            self.started.append(self.clock.now)
            row = {"dataset_id": "dataset", "operation": f"op-{shard}", "status": "failed" if shard == 2 else "verified"}
            write(destination, report([row]))
            self.report_mutation(shard, destination)
            self.clock.sleep(0.2)
            self.completed.append(self.clock.now)
            return 4 if shard == 2 else 0
        self.assertEqual(env, {})
        if "--output-plan" in argv:
            shard = int(argv[argv.index("--shard-index") + 1])
            self.calls.append(("plan", shard))
            self.clock.sleep(0.15)
            plan = {
                "schema_version": "datapan.runtime-freshness-batch.v1", "generated_at": "2026-01-01T10:00:00Z",
                "queue": "mock-queue", "registry": "mock-registry",
                "registry_snapshot": self.snapshot.copy(),
                "selection": {"rotation_seed": 19, "shard_index": shard, "shard_count": 8, "batch_size": 1,
                              "selected_operations": 1, "eligible_operations": 8, "offset": shard, "wrapped": False},
                "operations": [{"dataset_id": "dataset", "operation": f"op-{shard}", "priority": 1,
                                "identity_key": f"identity-{shard}", "operation_seq": None, "classification": "mock"}],
            }
            self.plan_mutation(shard, plan)
            write(Path(argv[argv.index("--output-plan") + 1]), plan)
            write(Path(argv[argv.index("--output-registry") + 1]), [])
            return 0
        if argv[0] == str(self.merge_binary):
            self.calls.append(("merge", None))
            self.assertEqual(argv[1:4], ["catalog", "verify", "merge"])
            paths = [Path(argv[index + 1]) for index, item in enumerate(argv) if item == "--input"]
            self.assertEqual([path.parent.name for path in paths], [f"shard-{i}" for i in range(8)])
            value = report([row for path in paths for row in read(path)["results"]])
            self.merge_mutation(value)
            write(Path(argv[argv.index("--output") + 1]), value)
            return 0
        self.calls.append(("receipt", None))
        self.assertTrue(argv[1].endswith("/consolidate-runtime-freshness-run.py"))
        # Use the real Registry receipt contract, never the real CLI.
        return subprocess.run(argv, cwd=cwd, env={"PYTHONDONTWRITEBYTECODE": "1"},
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode

    def assert_not_admitted(self):
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.base.iterdir()), [])

    def test_eight_sequential_triples_and_real_receipt(self):
        self.run_shards()
        self.assertEqual(self.calls, [(step, i) for i in range(8) for step in ("plan", "verify", "inspect")]
                         + [("merge", None), ("receipt", None)])
        for index in range(1, 8):
            self.assertGreaterEqual(self.started[index], self.completed[index - 1] + 1)
        for shard in range(8):
            directory = self.output / f"shard-{shard}"
            self.assertEqual(sorted(path.name for path in directory.iterdir()),
                             ["batch-plan.json", "exit-code.txt", "verification.json"])
            self.assertEqual((directory / "exit-code.txt").read_text(), "4\n" if shard == 2 else "0\n")
        receipt = read(self.output / "consolidated/run-receipt.json")
        self.assertEqual(receipt["summary"], {"expected_shards": 8, "shards": 8, "planned_operations": 8,
                                              "reported_results": 8, "verified": 7, "failed": 1, "skipped": 0, "unknown": 0})
        self.assertTrue(receipt["identity_equality"]["equal"])

    def test_stop_reason_or_retry_after_prevents_even_next_plan(self):
        for reason in MODULE.StopReason:
            with self.subTest(reason=reason):
                self.calls.clear()
                self.evidence = lambda _shard: MODULE.ThrottleEvidence(reason, reason is MODULE.StopReason.NONE, {}, 1)
                self.report_mutation = lambda _, path: path.unlink()  # partial CLI stop is not a valid result
                with self.assertRaisesRegex(MODULE.GuardStop, "provider throttle"):
                    self.run_shards()
                self.assertEqual(self.calls, [("plan", 0), ("verify", 0), ("inspect", 0)])
                self.assert_not_admitted()

    def test_rejects_absent_or_malformed_throttle_evidence(self):
        for value in (None, MODULE.ThrottleEvidence(MODULE.StopReason.NONE, None, {}, 1),
                      MODULE.ThrottleEvidence(MODULE.StopReason.NONE, False, {}, 0.5),
                      MODULE.ThrottleEvidence(MODULE.StopReason.NONE, False, {"host": True}, 1)):
            with self.subTest(value=value):
                self.evidence = lambda _shard: value
                with self.assertRaisesRegex(MODULE.GuardStop, "invalid throttle evidence"):
                    self.run_shards()
                self.assert_not_admitted()

    def test_report_missing_ambiguous_malformed_or_unsafe(self):
        mutations = (
            lambda path: path.unlink(),
            lambda path: path.write_text('{"results": [], "results": []}'),
            lambda path: path.write_text('{"bad": NaN}'),
            lambda path: write(path, report([])),
            lambda path: write(path, report(read(path)["results"] * 2)),
            lambda path: write(path, read(path) | {"params": {"raw": "mock-value"}}),
            lambda path: write(path, read(path) | {"note": "https://mock.invalid/raw"}),
            lambda path: write(path, report([read(path)["results"][0] | {
                "provider_status": {"error_message": "mock-value"},
            }])),
        )
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                self.calls.clear()
                self.report_mutation = lambda _, path: mutate(path)
                with self.assertRaises(MODULE.GuardStop) as error:
                    self.run_shards()
                self.assertNotIn("mock-value", str(error.exception))
                self.assertNotIn("mock.invalid", str(error.exception))
                self.assertEqual(self.calls, [("plan", 0), ("verify", 0), ("inspect", 0)])
                self.assert_not_admitted()

    def test_raw_throttle_cannot_be_overridden_by_adapter_or_success_fields(self):
        outcomes = [{"http_status": 429}]
        for code in (22, "23", "429"):
            outcomes.extend((
                {"http_status": 200, "provider_status": {"code": code, "reason_code": "00", "ok": True}},
                {"http_status": 200, "provider_status": {"code": "00", "reason_code": code, "ok": True}},
            ))
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                self.calls.clear()

                def mutate(shard, path):
                    if shard == 2:
                        write(path, report([read(path)["results"][0] | outcome]))

                self.report_mutation = mutate
                with self.assertRaisesRegex(MODULE.GuardStop, "provider throttle"):
                    self.run_shards()
                self.assertEqual(self.calls, [(step, i) for i in (0, 1) for step in ("plan", "verify", "inspect")]
                                 + [("plan", 2), ("verify", 2)])
                self.assert_not_admitted()

    def test_rejects_rebound_shard_snapshot_or_manifest_before_cli(self):
        for key in self.snapshot:
            for shard in (0, 2):
                with self.subTest(key=key, shard=shard):
                    self.calls.clear()

                    def rebind(current, plan):
                        if current == shard:
                            plan["registry_snapshot"][key] = "9" * 64

                    self.plan_mutation = rebind
                    with self.assertRaisesRegex(MODULE.GuardStop, "trusted registry snapshot"):
                        self.run_shards()
                    self.assertEqual(self.calls[-1], ("plan", shard))
                    self.assert_not_admitted()

    def test_rejects_rebound_operation_contract_before_cli(self):
        def rebind(_shard, plan):
            row = plan["operations"][0]
            row["contract_binding"] = {
                "schema_version": "datapan.runtime-freshness-plan-contract-binding.v1",
                "identity_key": row["identity_key"], "source_id": "data_go_kr", "dataset_id": row["dataset_id"],
                "upstream_api_id": "fixture", "operation_key": "fixture", "source_identity_sha256": "1" * 64,
                "method_action_sha256": "2" * 64, "parameter_contract_sha256": "3" * 64,
                "contract_sha256": "4" * 64, "source_snapshot_sha256": "5" * 64,
                "operation_manifest_sha256": self.snapshot["operation_manifest_sha256"],
            }

        self.plan_mutation = rebind
        with self.assertRaisesRegex(MODULE.GuardStop, "trusted plan"):
            self.run_shards()
        self.assertEqual(self.calls, [("plan", 0)])
        self.assert_not_admitted()

    def test_plan_overlap_stops_before_second_verification(self):
        def overlap(shard, plan):
            if shard == 1:
                plan["operations"][0]["identity_key"] = "identity-0"

        self.plan_mutation = overlap
        with self.assertRaisesRegex(MODULE.GuardStop, "overlapping shard plans"):
            self.run_shards()
        self.assertEqual(self.calls, [("plan", 0), ("verify", 0), ("inspect", 0), ("plan", 1)])
        self.assert_not_admitted()

    def test_merge_cannot_change_rows(self):
        self.merge_mutation = lambda packet: packet["results"][0].update({"reason": "changed"})
        with self.assertRaisesRegex(MODULE.GuardStop, "merge changed shard results"):
            self.run_shards()
        self.assertEqual(self.calls[-1], ("merge", None))
        self.assert_not_admitted()

    def test_shared_deadline_includes_setup_and_prevents_next_call(self):
        self.assertEqual(MODULE.Budget(90).deadline, 3400)
        self.assertEqual(MODULE.Budget(-3498).deadline, 102)
        with self.assertRaisesRegex(MODULE.GuardStop, "deadline exceeded"):
            self.run_shards(job_started=-3498)
        self.assertEqual(self.calls, [])
        self.assert_not_admitted()

    def test_timeout_during_cooldown_does_not_start_second_cli(self):
        self.clock.now = 100
        with self.assertRaisesRegex(MODULE.GuardStop, "insufficient time for shard cooldown"):
            self.run_shards(job_started=-3496.9)
        self.assertEqual(self.calls, [("plan", 0), ("verify", 0), ("inspect", 0), ("plan", 1)])
        self.assert_not_admitted()

    def test_refuses_stale_output(self):
        self.output.mkdir()
        with self.assertRaisesRegex(MODULE.GuardStop, "output already exists"):
            self.run_shards()
        self.assertEqual(self.calls, [])

    def test_final_rename_timeout_and_signal_roll_back(self):
        promote = MODULE.Publication.promote
        for outcome in ("deadline", "signal"):
            with self.subTest(outcome=outcome):
                self.clock.now = 100

                def interrupted(publication, candidate):
                    promote(publication, candidate)
                    if outcome == "deadline":
                        self.clock.now += 4000
                    else:
                        signal.raise_signal(signal.SIGTERM)

                error = MODULE.GuardStop if outcome == "deadline" else KeyboardInterrupt
                with patch.object(MODULE.Publication, "promote", interrupted), self.assertRaises(error):
                    self.run_shards()
                self.assert_not_admitted()

    def test_scratch_cleanup_error_rolls_back_admitted_output(self):
        cleanup = tempfile.TemporaryDirectory.cleanup

        def fail_after_cleanup(directory):
            cleanup(directory)
            raise OSError("mock scratch cleanup error")

        with patch.object(tempfile.TemporaryDirectory, "cleanup", fail_after_cleanup):
            with self.assertRaisesRegex(MODULE.GuardStop, "freshness step failed"):
                self.run_shards()
        self.assert_not_admitted()

    def test_final_admission_cannot_replace_concurrent_empty_output(self):
        promote = MODULE.Publication.promote
        other = None

        def race(publication, candidate):
            nonlocal other
            self.output.mkdir()
            other = self.output.stat().st_ino
            promote(publication, candidate)

        with patch.object(MODULE.Publication, "promote", race):
            with self.assertRaisesRegex(MODULE.GuardStop, "could not admit"):
                self.run_shards()
        self.assertEqual(self.output.stat().st_ino, other)
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(list(self.base.iterdir()), [self.output])

    def test_leaking_adapter_exception_is_replaced(self):
        error_with_raw_values = MODULE.GuardStop("mock-sensitive-value")
        with patch.object(self, "inspect", side_effect=error_with_raw_values):
            with self.assertRaisesRegex(MODULE.GuardStop, "could not read throttle evidence") as error:
                self.run_shards()
        self.assertNotIn("mock-sensitive-value", str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)
        self.assert_not_admitted()


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux workflow process-group contract")
class ProcessTests(unittest.TestCase):
    def test_direct_invocation_cannot_launch_any_verifier(self):
        run = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(run.stdout, "")
        self.assertIn("staging only", run.stderr)

    def test_silent_subprocess_and_whole_group_cleanup_on_return_and_timeout(self):
        # A descendant writes its PID then waits; its parent either exits
        # normally or hangs. In both cases the group must stop before return.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for hang in (False, True):
                with self.subTest(hang=hang):
                    pid_file = root / str(hang)
                    descendant = "import os, pathlib, sys, time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)"
                    child = """
import pathlib, subprocess, sys, time
subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])
while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.01)
print('mock-sensitive-stdout', flush=True)
print('mock-sensitive-stderr', file=sys.stderr, flush=True)
if sys.argv[3] == 'True': time.sleep(60)
raise SystemExit(4)
"""
                    outer = """
import importlib.util, pathlib, sys, time
script = pathlib.Path(sys.argv[1]); sys.path.insert(0, str(script.parent))
spec = importlib.util.spec_from_file_location('guard', script)
module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
budget = module.Budget(time.monotonic())
try:
    code = module.run_step([sys.executable, '-c', *sys.argv[2:]], cwd=pathlib.Path.cwd(), env={},
                           budget=budget, deadline=budget.step(1.5))
except module.GuardStop:
    if sys.argv[-1] != 'True': raise
else:
    assert code == 4 and sys.argv[-1] == 'False'
"""
                    result = subprocess.run([sys.executable, "-c", outer, str(SCRIPT), child, descendant,
                                             str(pid_file), str(hang)], capture_output=True, timeout=8, check=False)
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))
                    pid = int(pid_file.read_text())
                    stat_file = Path(f"/proc/{pid}/stat")
                    until = time.monotonic() + 1
                    while time.monotonic() < until:
                        try:
                            state = stat_file.read_text().rsplit(") ", 1)[1][0]
                        except FileNotFoundError:
                            break
                        if state == "Z":
                            break  # stopped, awaiting its adoptive parent's reap
                        time.sleep(0.02)
                    else:
                        os.kill(pid, signal.SIGKILL)
                        self.fail("descendant survived subprocess-group cleanup")
