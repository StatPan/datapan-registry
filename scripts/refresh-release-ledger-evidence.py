#!/usr/bin/env python3
"""Refresh release-ledger evidence to a bounded fixed point."""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import pathlib
import subprocess
import sys
from collections.abc import Callable, Sequence


from release_generator_inventory import Command, DEPENDENT_WRITE_COMMANDS, REFRESH_DEPENDENT_EVIDENCE, WRITE_COMMANDS


DEFAULT_MAX_ITERATIONS = 5
DEPENDENT_MAX_ROUNDS = 5


COMPLETENESS_REGRESSION_COMMAND = Command((
    "python3", "-m", "unittest",
    "tests/test_generate_completeness_proof_rollup.py",
    "tests/test_completeness_publication_evidence.py",
    "tests/test_completeness_scope_registration.py",
    "tests/test_completeness_proof_rollup_cli.py",
    "tests/test_completeness_future_observation_chain.py",
))
COMPLETENESS_REGRESSION_SKIP_ENV = "REGISTRY_TEST_SKIP_COMPLETENESS_REGRESSION"
PARALLEL_WORKERS_ENV = "REFRESH_LEDGER_PARALLEL_WORKERS"


ARTIFACT_CHECK_COMMANDS: tuple[Command, ...] = (
    Command(("python3", "scripts/sync-release-schema-artifacts.py", "--check")),
    Command(("python3", "scripts/sync-release-manifest-artifacts.py", "--check")),
    Command(("python3", "scripts/validate-source-reference-drift.py")),
    Command(("python3", "scripts/validate-source-runtime-candidates.py")),
    Command(("python3", "scripts/validate-source-runtime-evidence-plans.py")),
    Command(("python3", "scripts/generate-diagnostic-current-source-applicability.py", "--check")),
    Command(("python3", "scripts/validate-diagnostic-current-source-applicability.py")),
    Command(("python3", "-m", "unittest", "tests/test_diagnostic_current_source_applicability.py")),
    Command(("python3", "scripts/validate-health-runtime-observation-plan.py")),
    Command(("python3", "scripts/validate-regional-baseline-source-provenance.py")),
    Command(("python3", "scripts/validate-release-ledger-ownership.py")),
    Command(("python3", "scripts/validate-release-ledger-goal-audit.py")),
    Command(("python3", "scripts/generate-source-contract-rollup.py", "--check")),
    Command(("python3", "scripts/generate-error-action-routing-rollup.py", "--check")),
    Command(("python3", "scripts/generate-failure-recovery-rollup.py", "--check")),
    Command(("python3", "scripts/generate-operation-denominator-rollup.py", "--check")),
    Command(("python3", "scripts/generate-completeness-proof-rollup.py", "--check")),
    Command(("python3", "scripts/validate-data-go-kr-operation-manifest.py")),
    Command(("python3", "scripts/generate-current-runtime-evidence-projection.py", "--check")),
    Command(("python3", "scripts/generate-runtime-freshness-queue.py", "--check")),
    Command(("python3", "scripts/generate-sustainable-coverage.py", "--check")),
    Command(("python3", "scripts/generate-runtime-evidence-growth.py", "--check")),
    Command(("python3", "scripts/generate-source-runtime-evidence-rollup.py", "--check")),
    Command(("python3", "scripts/validate-source-runtime-evidence-rollup.py")),
    Command(("python3", "scripts/generate-source-runtime-remediation-map.py", "--check")),
    Command(("python3", "scripts/generate-credential-runtime-evidence-policy.py", "--check")),
    Command(("python3", "scripts/generate-credential-runtime-collection-preflight.py", "--check")),
    Command(("python3", "scripts/generate-credential-runtime-runner-readiness.py", "--check")),
    Command(("python3", "scripts/generate-credential-runtime-receipt-collection-queue.py", "--check")),
    Command(("python3", "scripts/generate-credential-runtime-review-handoff.py", "--check")),
    Command(("python3", "scripts/generate-credential-runtime-operator-packets.py", "--check")),
    Command(("python3", "scripts/generate-credential-runtime-collection-execution-plan.py", "--check")),
    Command(("python3", "scripts/run-credential-runtime-operator-workflow.py", "--self-test")),
    Command(("python3", "scripts/run-credential-runtime-operator-workflow.py", "--check")),
    Command(("python3", "scripts/promote-credential-runtime-session-review.py", "--self-test")),
    Command(("python3", "scripts/promote-credential-runtime-session-review.py", "--check")),
    Command(("python3", "scripts/validate-credential-runtime-manual-review-decision.py")),
    Command(("python3", "scripts/generate-credential-runtime-manual-review-technical-rebinding.py", "--check")),
    Command(("python3", "scripts/generate-credential-runtime-manual-review-acceptance.py", "--check")),
    Command(("python3", "scripts/generate-credential-runtime-manual-review-acceptance-packet.py", "--check")),
    Command(("python3", "scripts/generate-impact-plan-rollup.py", "--check")),
    Command(("python3", "scripts/generate-release-distribution-footprint.py", "--check")),
    Command(("python3", "scripts/generate-release-version-decision.py", "--check")),
    Command(("python3", "scripts/generate-release-shard-consumer-proof.py", "--check")),
    Command(("python3", "scripts/generate-release-consumer-compatibility.py", "--check")),
    Command(("python3", "scripts/validate-release-consumer-compatibility.py")),
    Command(("python3", "scripts/generate-release-operational-pressure.py", "--check")),
    Command(("python3", "scripts/generate-release-consumer-decision.py", "--check")),
    Command(("python3", "scripts/generate-release-ledger-goal-completion-audit.py", "--check")),
    Command(("python3", "scripts/generate-release-goal-finish-preflight.py", "--check")),
    Command(("python3", "scripts/generate-release-goal-continuation-queue.py", "--check")),
    Command(("python3", "scripts/run-release-goal-continuation-ticket-packet.py", "--self-test")),
    Command(("python3", "scripts/generate-release-goal-operating-contract.py", "--check")),
    Command(("python3", "scripts/guard-release-goal-finish.py", "--self-test")),
    Command(("python3", "scripts/generate-release-assembly-receipt.py", "--check")),
)
CHECK_COMMANDS = (*ARTIFACT_CHECK_COMMANDS, COMPLETENESS_REGRESSION_COMMAND)


class ConvergenceError(RuntimeError):
    """Raised when release evidence does not converge within the iteration limit."""


def run_command(command: Command) -> bool:
    print(f"+ {command.label}", flush=True)
    result = subprocess.run(command.argv, check=False)
    if result.returncode == 0:
        return True
    if command.transient:
        print(f"transient failure allowed before fixed-point convergence: {command.label}", file=sys.stderr)
        return False
    raise subprocess.CalledProcessError(result.returncode, command.argv)


def run_commands(commands: Sequence[Command]) -> bool:
    ok = True
    for command in commands:
        ok = run_command(command) and ok
    return ok


def _skip_completeness_regression() -> bool:
    return os.environ.get(COMPLETENESS_REGRESSION_SKIP_ENV) == "1"


def selected_check_commands() -> tuple[Command, ...]:
    if _skip_completeness_regression():
        return ARTIFACT_CHECK_COMMANDS
    return CHECK_COMMANDS


def _parallel_workers() -> int:
    raw = os.environ.get(PARALLEL_WORKERS_ENV, "").strip()
    if not raw:
        return 1
    try:
        value = int(raw)
    except ValueError:
        return 1
    return max(1, value)


def _run_completeness_regression(workers: int) -> None:
    argv = COMPLETENESS_REGRESSION_COMMAND.argv
    if workers > 1:
        argv = (
            sys.executable,
            "scripts/run-parallel-unittest.py",
            "--workers",
            str(workers),
            *argv[3:],
        )
    result = subprocess.run(argv, check=False)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, argv)


def _run_artifact_checks(commands: Sequence[Command], workers: int) -> bool:
    if workers <= 1 or not commands:
        for command in commands:
            result = subprocess.run(command.argv, check=False)
            if result.returncode != 0:
                print(f"check not yet converged: {command.label}", file=sys.stderr)
                return False
        return True

    failed: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(commands))) as pool:
        future_map = {
            pool.submit(subprocess.run, command.argv, check=False): command
            for command in commands
        }
        for future in concurrent.futures.as_completed(future_map):
            if future.result().returncode != 0:
                failed.append(future_map[future].label)

    for label in failed:
        print(f"check not yet converged: {label}", file=sys.stderr)
    return not failed


def run_check_commands(commands: Sequence[Command]) -> bool:
    workers = _parallel_workers()
    artifact_commands = tuple(c for c in commands if c != COMPLETENESS_REGRESSION_COMMAND)
    if not _run_artifact_checks(artifact_commands, workers):
        return False
    if COMPLETENESS_REGRESSION_COMMAND in commands:
        _run_completeness_regression(workers)
    return True


def converge(
    *,
    max_iterations: int,
    refresh_once: Callable[[int], bool],
    checks_pass: Callable[[int], bool],
) -> int:
    if max_iterations < 1:
        raise ValueError("max_iterations must be at least 1")
    for iteration in range(1, max_iterations + 1):
        refresh_once(iteration)
        if checks_pass(iteration):
            return iteration
    raise ConvergenceError(f"release ledger evidence did not converge after {max_iterations} iteration(s)")


# The manifest captures all other dependent outputs after the final sync.
DEPENDENT_OUTPUTS = (
    pathlib.Path("manifest.json"),
    pathlib.Path("docs/release-ledger-goal-completion-audit.json"),
    pathlib.Path("reports/credential-runtime-manual-review-technical-rebinding.json"),
)


def refresh_dependent_evidence() -> int:
    def snapshot() -> tuple[bytes, ...]:
        return tuple(path.read_bytes() for path in DEPENDENT_OUTPUTS)

    for round_number in range(1, DEPENDENT_MAX_ROUNDS + 1):
        print(f"== release ledger dependent evidence round {round_number} ==", flush=True)
        before = snapshot()
        if run_commands(DEPENDENT_WRITE_COMMANDS) and snapshot() == before:
            return round_number
    raise ConvergenceError(
        f"release ledger dependent evidence did not converge after {DEPENDENT_MAX_ROUNDS} rounds"
    )


def refresh(max_iterations: int) -> int:
    workers = _parallel_workers()

    def refresh_once(iteration: int) -> bool:
        print(f"== release ledger evidence refresh iteration {iteration} ==", flush=True)
        return run_commands(WRITE_COMMANDS)

    def checks_pass(iteration: int) -> bool:
        print(f"== release ledger evidence convergence check {iteration} ==", flush=True)
        return _run_artifact_checks(ARTIFACT_CHECK_COMMANDS, workers)

    iteration = converge(max_iterations=max_iterations, refresh_once=refresh_once, checks_pass=checks_pass)
    # Regression failures are terminal: another write cannot repair a failed test.
    if not _skip_completeness_regression():
        _run_completeness_regression(workers)
    return iteration


def check() -> None:
    if not run_check_commands(selected_check_commands()):
        raise ConvergenceError("release ledger evidence is stale; run `python3 scripts/refresh-release-ledger-evidence.py --write`")


def self_test() -> None:
    labels = [command.label for command in WRITE_COMMANDS]
    operation_manifest = "python3 scripts/generate-data-go-kr-operation-manifest.py"
    completeness_rollup = "python3 scripts/generate-completeness-proof-rollup.py --write"
    denominator_rollup = "python3 scripts/generate-operation-denominator-rollup.py"
    if not (
        labels.index(operation_manifest)
        < labels.index(denominator_rollup)
        < labels.index(completeness_rollup)
    ):
        raise ValueError("self-test failed: #605 operation inventory must precede denominator and completeness consumers")
    dependent_write = REFRESH_DEPENDENT_EVIDENCE.label
    regional_pin = "python3 scripts/generate-regional-baseline-source-provenance.py"
    if labels.index(regional_pin) <= labels.index(dependent_write):
        raise ValueError("self-test failed: regional consumer pin must follow the final manifest sync")

    calls: list[str] = []

    def refresh_once(iteration: int) -> bool:
        calls.append(f"refresh:{iteration}")
        return True

    def checks_pass(iteration: int) -> bool:
        calls.append(f"check:{iteration}")
        return iteration >= 3

    converged = converge(max_iterations=5, refresh_once=refresh_once, checks_pass=checks_pass)
    if converged != 3:
        raise ValueError("self-test failed: expected convergence on iteration 3")
    if calls != ["refresh:1", "check:1", "refresh:2", "check:2", "refresh:3", "check:3"]:
        raise ValueError("self-test failed: unexpected convergence call order")

    try:
        converge(max_iterations=2, refresh_once=refresh_once, checks_pass=lambda _iteration: False)
    except ConvergenceError:
        return
    raise ValueError("self-test failed: non-converging refresh was accepted")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="refresh release evidence until checks converge")
    mode.add_argument("--write-dependent-evidence", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument("--check", action="store_true", help="fail when release evidence is not converged")
    mode.add_argument("--self-test", action="store_true", help="test the fixed-point convergence loop")
    parser.add_argument("--max-iterations", type=int, default=DEFAULT_MAX_ITERATIONS)
    args = parser.parse_args()

    try:
        if args.self_test:
            self_test()
            print("ok release ledger evidence refresh self-test")
            return 0
        if args.write_dependent_evidence:
            rounds = refresh_dependent_evidence()
            print(f"ok release ledger dependent evidence (rounds={rounds})")
            return 0
        if args.check:
            check()
            print("ok release ledger evidence fixed point")
            return 0
        iterations = refresh(args.max_iterations)
    except Exception as exc:  # noqa: BLE001 - release operators need the failed command/invariant
        print(f"FAIL release ledger evidence refresh: {exc}", file=sys.stderr)
        return 1

    print(f"ok release ledger evidence fixed point (iterations={iterations})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
