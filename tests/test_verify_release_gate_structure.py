from __future__ import annotations

import importlib.util
import os
import pathlib
import re
import shlex
import sys
import unittest
from copy import deepcopy
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).parents[1]
WORKFLOW = ROOT / ".github/workflows/verify-release.yml"
DRAFT_WORKFLOW = ROOT / ".github/workflows/release-draft.yml"
MODULE_PATH = ROOT / "scripts/refresh-release-ledger-evidence.py"
SPEC = importlib.util.spec_from_file_location("refresh_release_ledger_evidence_gate", MODULE_PATH)
assert SPEC and SPEC.loader
refresh = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = refresh
with mock.patch.object(sys, "path", [str(MODULE_PATH.parent), *sys.path]):
    SPEC.loader.exec_module(refresh)
    from release_generator_inventory import FAST_WRITE_BATCHES, expand_write_commands


COMPLETENESS_MODULES = (
    "tests/test_generate_completeness_proof_rollup.py",
    "tests/test_completeness_publication_evidence.py",
    "tests/test_completeness_scope_registration.py",
    "tests/test_completeness_proof_rollup_cli.py",
    "tests/test_completeness_future_observation_chain.py",
)


# These commands check archives built under ignored runner-local paths; they
# do not compare committed artifacts and still run in the full workflow.
RUNNER_LOCAL_ARCHIVE_CHECKS = {
    "package-registry-shards.py": ".datapan/ci/full-data-go-kr-shards.tar.gz",
    "package-registry-release.py": ".datapan/release-assets/datapan-registry-snapshot.zip",
}


def _workflow_checks(workflow: dict) -> list[tuple[str, str | None]]:
    checks = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            run = step.get("run", "").replace("\\\n", "")
            for line in run.splitlines():
                match = re.match(r"^\s*python(?:3(?:\.\d+)?)?\s+(?:\.\.?/)?scripts/([^\s]+)(.*)$", line)
                if not match:
                    continue
                name, arguments = match.groups()
                argv = shlex.shlex(arguments, posix=True, punctuation_chars="|;&")
                argv.whitespace_split = True
                for arg in argv:
                    if arg and all(char in "|;&" for char in arg):
                        break
                    if arg == "--check":
                        checks.append((name, next(argv, None)))
                        break
                    if arg.startswith("--check="):
                        checks.append((name, arg.partition("=")[2]))
                        break
    return checks


def _run_steps(workflow: dict) -> list[str]:
    runs: list[str] = []
    for step in workflow["jobs"]["verify"]["steps"]:
        if isinstance(step, dict) and isinstance(step.get("run"), str):
            runs.append(step["run"])
    return runs



# Exact argv strings removed from the policy-artifact step because refresh
# --check repeats them on the same checkout. Each is read-only under --check,
# nothing earlier in the step writes the checkout, and none is a fragment that
# generate-release-assembly-receipt.py requires to stay in verify-release.yml.
# The other exact duplicates stay in the step: the assembly receipt fails when
# their text is absent, so removing them would make the required gate red.
WORKFLOW_EXACT_DUPLICATE_FAST_CHECKS = (
    "python3 scripts/sync-release-schema-artifacts.py --check",
    "python3 scripts/sync-release-manifest-artifacts.py --check",
    "python3 scripts/validate-source-reference-drift.py",
    "python3 scripts/validate-source-runtime-candidates.py",
    "python3 scripts/validate-source-runtime-evidence-plans.py",
    "python3 scripts/generate-diagnostic-current-source-applicability.py --check",
    "python3 scripts/validate-diagnostic-current-source-applicability.py",
    "python3 -m unittest tests/test_diagnostic_current_source_applicability.py",
    "python3 scripts/validate-regional-baseline-source-provenance.py",
    "python3 scripts/generate-failure-recovery-rollup.py --check",
    "python3 scripts/generate-operation-denominator-rollup.py --check",
    "python3 scripts/generate-completeness-proof-rollup.py --check",
    "python3 scripts/validate-data-go-kr-operation-manifest.py",
    "python3 scripts/generate-current-runtime-evidence-projection.py --check",
    "python3 scripts/generate-runtime-freshness-queue.py --check",
    "python3 scripts/generate-sustainable-coverage.py --check",
    "python3 scripts/generate-runtime-evidence-growth.py --check",
    "python3 scripts/generate-release-shard-consumer-proof.py --check",
    "python3 scripts/generate-release-operational-pressure.py --check",
)


def _policy_artifact_step(workflow: dict) -> str:
    verify = workflow["jobs"]["verify"]
    step = next(item for item in verify["steps"] if item.get("name") == "Validate registry policy artifacts")
    return step["run"]


class VerifyReleaseGateStructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))

    def test_required_verify_job_has_exactly_one_unconditional_refresh_check(self) -> None:
        runs = _run_steps(self.workflow)
        matches = [run for run in runs if "scripts/refresh-release-ledger-evidence.py --check" in run]
        self.assertEqual(len(matches), 1)
        command = matches[0]
        self.assertNotIn("|| true", command)
        self.assertNotIn("continue-on-error", command)
        refresh_line = next(line for line in command.splitlines() if "scripts/refresh-release-ledger-evidence.py --check" in line)
        self.assertNotIn("#", refresh_line)
        verify = self.workflow["jobs"]["verify"]
        self.assertEqual(verify["if"], "${{ !cancelled() }}")
        for step in verify["steps"]:
            self.assertFalse(step.get("continue-on-error", False))
        refresh_step = next(step for step in verify["steps"] if "scripts/refresh-release-ledger-evidence.py --check" in step.get("run", ""))
        if "if" in refresh_step:
            self.assertEqual(refresh_step["if"], "needs.scope.outputs.mode == 'full'")
            scope_job = self.workflow["jobs"]["scope"]
            scope_steps = [
                step for step in scope_job["steps"]
                if step.get("id") == "classify"
                and "scripts/classify-verify-release-scope.py" in step.get("run", "")
            ]
            self.assertEqual(len(scope_steps), 1)
            self.assertNotIn("if", scope_steps[0])

    def test_fast_gate_blocks_both_proof_jobs_and_preserves_required_result(self) -> None:
        jobs = self.workflow["jobs"]
        self.assertEqual(next(iter(jobs)), "scope")
        self.assertNotIn("if", jobs["scope"])
        self.assertEqual(jobs["verify-fast"]["needs"], "scope")
        self.assertEqual(jobs["verify-fast"]["if"], "${{ !cancelled() }}")
        self.assertTrue(any(step.get("run") == "make verify-fast" for step in jobs["verify-fast"]["steps"]))
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        for job in ("diagnostic-candidate", "verify"):
            self.assertEqual(jobs[job]["needs"], ["scope", "verify-fast"])
            self.assertEqual(jobs[job]["if"], "${{ !cancelled() }}")
            barrier = jobs[job]["steps"][0]
            self.assertEqual(barrier["if"], "needs.verify-fast.result != 'success'")
            self.assertIn("exit 1", barrier["run"])

    def test_committed_output_checks_have_fast_generators(self) -> None:
        self.assert_committed_output_checks_have_fast_generators(self.workflow)

    def test_completeness_fixture_suite_runs_on_exact_release_checkout(self) -> None:
        draft = yaml.safe_load(DRAFT_WORKFLOW.read_text(encoding="utf-8"))
        for workflow, job, condition in (
            (self.workflow, "verify", "needs.scope.outputs.mode == 'full'"),
            (draft, "draft", None),
        ):
            with self.subTest(job=job):
                steps = workflow["jobs"][job]["steps"]
                checkout, = [step for step in steps if step.get("name") == "Checkout registry"]
                sha_guard, = [step for step in steps if step.get("name") == "Verify the checked-out release commit"]
                policy, = [step for step in steps if step.get("name") == "Validate registry policy artifacts"]
                self.assertLess(steps.index(checkout), steps.index(sha_guard))
                self.assertLess(steps.index(sha_guard), steps.index(policy))
                self.assertEqual(sha_guard["env"]["RELEASE_HEAD_SHA"], "${{ github.sha }}")
                self.assertIn('"$(git rev-parse HEAD)" != "${RELEASE_HEAD_SHA}"', sha_guard["run"])
                self.assertIn("exit 1", sha_guard["run"])
                for step in (sha_guard, policy):
                    self.assertEqual(step["working-directory"], checkout["with"]["path"])
                    self.assertEqual(step.get("if"), condition)
                    self.assertFalse(step.get("continue-on-error", False))
                self.assertEqual(
                    [line.strip() for line in policy["run"].splitlines()].count(
                        "python -m unittest tests/test_validate_completeness_proof.py"
                    ),
                    1,
                )
                for step in steps:
                    self.assertNotRegex(
                        step.get("run", ""),
                        r"(?m)^\s*python(?:3(?:\.\d+)?)?\s+(?:\./)?scripts/validate-completeness-proof\.py\b",
                    )

    def test_unmapped_multiline_check_fails_coverage(self) -> None:
        workflow = deepcopy(self.workflow)
        workflow["jobs"]["verify"]["steps"].append({"run": r"""
          python3 scripts/generate-unmapped-example.py \
            --output reports/example.json \
            --check | tee .datapan/ci/example.log
        """})
        with self.assertRaisesRegex(AssertionError, r"generate-unmapped-example\.py"):
            self.assert_committed_output_checks_have_fast_generators(workflow)

    def assert_committed_output_checks_have_fast_generators(self, workflow: dict) -> None:
        # These --check commands prove semantics or validate a plan in memory;
        # they do not compare a generated committed file. Package checks use
        # only runner-local paths. Keep all those existing proof steps intact.
        proof_only = {
            "validate-release-goal-pr-boundary.py",
            "run-credential-runtime-collection.py",
            "run-credential-runtime-operator-workflow.py",
            "check-credential-runtime-github-secrets.py",
            "promote-credential-runtime-session-review.py",
            "refresh-release-ledger-evidence.py",  # expanded below
        }
        workflow_checks = _workflow_checks(workflow)
        found_archives = {name for name, _ in workflow_checks if name in RUNNER_LOCAL_ARCHIVE_CHECKS}
        self.assertEqual(found_archives, set(RUNNER_LOCAL_ARCHIVE_CHECKS))
        for name, target in workflow_checks:
            if name in RUNNER_LOCAL_ARCHIVE_CHECKS:
                self.assertEqual(target, RUNNER_LOCAL_ARCHIVE_CHECKS[name], f"{name} must check a runner-local archive")
        checks = {name for name, _ in workflow_checks if name not in RUNNER_LOCAL_ARCHIVE_CHECKS}
        checks.update(
            pathlib.PurePosixPath(command.argv[1]).name
            for command in refresh.CHECK_COMMANDS
            if command.argv[1].startswith("scripts/") and "--check" in command.argv
        )
        equivalent_writes = {
            "generate-operation-observation-plan.py": "regen-pinned-observation-plan.py",
        }
        commands = expand_write_commands(tuple(command for batch in FAST_WRITE_BATCHES for command in batch))
        writes = {pathlib.PurePosixPath(command.argv[1]).name for command in commands}
        self.assertEqual(proof_only - checks, set(), "remove obsolete check exclusions")
        self.assertEqual(
            {name for name in checks - proof_only if equivalent_writes.get(name, name) not in writes},
            set(),
            "add the missing committed-output generator to the fast inventory or classify the proof-only check",
        )
        # Several full checks regenerate byte-comparable outputs without a
        # literal --check flag (or from a unit test).
        for write in (
            "generate-source-report-inventory.py",
            "generate-source-runtime-evidence-rollup.py",
            "generate-operation-observation-plan-fixtures.py",
        ):
            self.assertIn(write, writes)

    def test_completeness_contract_and_selector_difference_are_exact(self) -> None:
        command = refresh.COMPLETENESS_REGRESSION_COMMAND.argv
        self.assertEqual(command[0:3], ("python3", "-m", "unittest"))
        self.assertEqual(command[3:], COMPLETENESS_MODULES)
        self.assertEqual(sum(item == refresh.COMPLETENESS_REGRESSION_COMMAND for item in refresh.CHECK_COMMANDS), 1)
        with mock.patch.dict(os.environ, {refresh.COMPLETENESS_REGRESSION_SKIP_ENV: "1"}, clear=True):
            selected = refresh.selected_check_commands()
        self.assertEqual([c for c in refresh.CHECK_COMMANDS if c not in selected], [refresh.COMPLETENESS_REGRESSION_COMMAND])
        self.assertEqual(selected, tuple(c for c in refresh.CHECK_COMMANDS if c != refresh.COMPLETENESS_REGRESSION_COMMAND))

    def test_opt_out_is_not_workflow_global_job_or_step_environment(self) -> None:
        for path in (ROOT / ".github/workflows/verify-release.yml", ROOT / ".github/workflows/runtime-freshness-import.yml"):
            if not path.exists():
                continue
            value = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertNotIn(refresh.COMPLETENESS_REGRESSION_SKIP_ENV, value.get("env", {}))
            for job in value.get("jobs", {}).values():
                self.assertNotIn(refresh.COMPLETENESS_REGRESSION_SKIP_ENV, job.get("env", {}))
                for step in job.get("steps", []):
                    self.assertNotIn(refresh.COMPLETENESS_REGRESSION_SKIP_ENV, step.get("env", {}))

    def test_default_failure_and_opt_out_failure_propagation(self) -> None:
        failing = type("Result", (), {"returncode": 1})()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(refresh.subprocess, "run", return_value=failing):
            self.assertFalse(refresh.run_check_commands(refresh.selected_check_commands()))
        with mock.patch.dict(os.environ, {refresh.COMPLETENESS_REGRESSION_SKIP_ENV: "1"}, clear=True), mock.patch.object(refresh.subprocess, "run", return_value=failing):
            self.assertFalse(refresh.run_check_commands(refresh.selected_check_commands()))
        with self.assertRaises(refresh.ConvergenceError):
            refresh.converge(max_iterations=1, refresh_once=lambda _: True, checks_pass=lambda _: False)


    def test_deduplicated_fast_checks_still_run_inside_required_refresh_check(self) -> None:
        labels = [command.label for command in refresh.CHECK_COMMANDS]
        for label in WORKFLOW_EXACT_DUPLICATE_FAST_CHECKS:
            self.assertEqual(labels.count(label), 1, label)
        selected = refresh.selected_check_commands()
        self.assertEqual(
            [command.label for command in selected if command.label in WORKFLOW_EXACT_DUPLICATE_FAST_CHECKS],
            list(WORKFLOW_EXACT_DUPLICATE_FAST_CHECKS),
        )
        run = _policy_artifact_step(self.workflow)
        invocations = [line.strip() for line in run.splitlines() if line.strip().startswith("python")]
        for label in WORKFLOW_EXACT_DUPLICATE_FAST_CHECKS:
            workflow_form = label.replace("python3 ", "python ", 1)
            self.assertNotIn(workflow_form, invocations, workflow_form)
        self.assertEqual(invocations.count("python scripts/refresh-release-ledger-evidence.py --check"), 1)
        self.assertIn("python scripts/refresh-release-ledger-evidence.py --check", invocations)



if __name__ == "__main__":
    unittest.main()
