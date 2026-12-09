#!/usr/bin/env python3
"""Refresh release-ledger evidence to a bounded fixed point."""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass


DEFAULT_MAX_ITERATIONS = 5


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    transient: bool = False

    @property
    def label(self) -> str:
        return shlex.join(self.argv)


WRITE_COMMANDS: tuple[Command, ...] = (
    Command(("python3", "scripts/sync-release-schema-artifacts.py", "--write")),
    Command(("python3", "scripts/sync-release-manifest-artifacts.py", "--write")),
    Command(("python3", "scripts/generate-diagnostic-current-source-applicability.py", "--write")),
    Command(("python3", "scripts/generate-source-contract-rollup.py")),
    Command(("python3", "scripts/generate-error-action-routing-rollup.py")),
    Command(("python3", "scripts/generate-failure-recovery-rollup.py")),
    # The completeness proof rollup consumes the exact generated #605
    # operation-manifest inventory, so refresh it before its denominator and
    # proof consumers (not later in the convergence pass).
    Command(("python3", "scripts/generate-data-go-kr-operation-manifest.py")),
    Command(("python3", "scripts/generate-operation-denominator-rollup.py")),
    Command(("python3", "scripts/generate-completeness-proof-rollup.py", "--write")),
    Command(("python3", "scripts/generate-current-runtime-evidence-projection.py")),
    Command(("python3", "scripts/generate-runtime-freshness-queue.py")),
    Command(("python3", "scripts/generate-sustainable-coverage.py")),
    Command(("python3", "scripts/generate-coverage-backlog.py")),
    Command(("python3", "scripts/generate-institution-api-overview.py")),
    Command(("python3", "scripts/generate-runtime-evidence-growth.py")),
    Command(("python3", "scripts/generate-readme-runtime-snapshot.py")),
    Command(("python3", "scripts/generate-source-report-inventory.py")),
    Command(("python3", "scripts/generate-source-runtime-evidence-rollup.py")),
    Command(("python3", "scripts/generate-source-runtime-readiness.py")),
    Command(("python3", "scripts/generate-source-runtime-remediation-map.py")),
    Command(("python3", "scripts/generate-credential-runtime-evidence-policy.py")),
    Command(("python3", "scripts/generate-credential-runtime-collection-preflight.py")),
    Command(("python3", "scripts/generate-credential-runtime-runner-readiness.py")),
    Command(("python3", "scripts/generate-credential-runtime-receipt-collection-queue.py")),
    Command(("python3", "scripts/generate-credential-runtime-review-handoff.py")),
    Command(("python3", "scripts/generate-credential-runtime-operator-packets.py")),
    Command(("python3", "scripts/generate-credential-runtime-collection-execution-plan.py")),
    Command(("python3", "scripts/generate-release-consumer-compatibility.py")),
    Command(("python3", "scripts/generate-credential-runtime-manual-review-technical-rebinding.py")),
    Command(("python3", "scripts/generate-credential-runtime-manual-review-acceptance.py")),
    Command(("python3", "scripts/generate-credential-runtime-manual-review-acceptance-packet.py")),
    Command(("python3", "scripts/generate-impact-plan-rollup.py"), transient=True),
    Command(("python3", "scripts/sync-release-manifest-artifacts.py", "--write")),
    Command(("python3", "scripts/generate-release-distribution-footprint.py")),
    Command(("python3", "scripts/generate-release-shard-consumer-proof.py")),
    Command(("python3", "scripts/generate-release-consumer-compatibility.py")),
    Command(("python3", "scripts/generate-release-operational-pressure.py")),
    Command(("python3", "scripts/generate-release-consumer-decision.py")),
    Command(("python3", "scripts/generate-release-ledger-goal-completion-audit.py")),
    Command(("python3", "scripts/generate-release-goal-finish-preflight.py")),
    Command(("python3", "scripts/generate-release-goal-continuation-queue.py")),
    Command(("python3", "scripts/generate-release-goal-operating-contract.py")),
    Command(("python3", "scripts/generate-release-assembly-receipt.py"), transient=True),
    Command(("python3", "scripts/sync-release-manifest-artifacts.py", "--write")),
    # The plan binds every manifest artifact except its own mutable digest entry,
    # so generate it only after all other manifest-owned release evidence.
    Command(("python3", "scripts/generate-health-runtime-observation-plan.py")),
    Command(("python3", "scripts/sync-release-manifest-artifacts.py", "--write")),
    # Generate version evidence last: it excludes only itself and must bind every
    # other finalized manifest artifact digest.
    Command(("python3", "scripts/generate-release-version-decision.py")),
    Command(("python3", "scripts/sync-release-manifest-artifacts.py", "--write")),
    # This fixture pins the final manifest but is not itself a manifest artifact,
    # so it must be generated after every manifest-owned release artifact.
    Command(("python3", "scripts/generate-regional-baseline-source-provenance.py")),
)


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


CHECK_COMMANDS: tuple[Command, ...] = (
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
    COMPLETENESS_REGRESSION_COMMAND,
    Command(("python3", "scripts/validate-data-go-kr-operation-manifest.py")),
    Command(("python3", "scripts/generate-current-runtime-evidence-projection.py", "--check")),
    Command(("python3", "scripts/generate-runtime-freshness-queue.py", "--check")),
    Command(("python3", "scripts/generate-sustainable-coverage.py", "--check")),
    Command(("python3", "scripts/validate-coverage-backlog.py")),
    Command(("python3", "scripts/validate-institution-api-overview.py")),
    Command(("python3", "scripts/generate-runtime-evidence-growth.py", "--check")),
    Command(("python3", "scripts/generate-readme-runtime-snapshot.py", "--check")),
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


def selected_check_commands() -> tuple[Command, ...]:
    if os.environ.get(COMPLETENESS_REGRESSION_SKIP_ENV) == "1":
        return tuple(command for command in CHECK_COMMANDS if command != COMPLETENESS_REGRESSION_COMMAND)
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


def _check_argv(command: Command, workers: int) -> tuple[str, ...]:
    if workers > 1 and command == COMPLETENESS_REGRESSION_COMMAND:
        return (
            sys.executable,
            "scripts/run-parallel-unittest.py",
            "--workers",
            str(workers),
            *command.argv[3:],
        )
    return command.argv


def run_check_commands(commands: Sequence[Command]) -> bool:
    workers = _parallel_workers()
    if workers <= 1:
        for command in commands:
            result = subprocess.run(command.argv, check=False)
            if result.returncode != 0:
                print(f"check not yet converged: {command.label}", file=sys.stderr)
                return False
        return True

    completeness_cmds = [c for c in commands if c == COMPLETENESS_REGRESSION_COMMAND]
    other_cmds = [c for c in commands if c != COMPLETENESS_REGRESSION_COMMAND]

    failed: list[str] = []
    if other_cmds:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(other_cmds))) as pool:
            future_map = {
                pool.submit(subprocess.run, c.argv, check=False): c
                for c in other_cmds
            }
            for fut in concurrent.futures.as_completed(future_map):
                cmd = future_map[fut]
                result = fut.result()
                if result.returncode != 0:
                    failed.append(cmd.label)

    for cmd in completeness_cmds:
        result = subprocess.run(_check_argv(cmd, workers), check=False)
        if result.returncode != 0:
            failed.append(cmd.label)

    if failed:
        for label in failed:
            print(f"check not yet converged: {label}", file=sys.stderr)
        return False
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


def refresh(max_iterations: int) -> int:
    def refresh_once(iteration: int) -> bool:
        print(f"== release ledger evidence refresh iteration {iteration} ==", flush=True)
        return run_commands(WRITE_COMMANDS)

    def checks_pass(iteration: int) -> bool:
        print(f"== release ledger evidence convergence check {iteration} ==", flush=True)
        return run_check_commands(selected_check_commands())

    return converge(max_iterations=max_iterations, refresh_once=refresh_once, checks_pass=checks_pass)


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
    manifest_sync_indices = [
        index
        for index, label in enumerate(labels)
        if label == "python3 scripts/sync-release-manifest-artifacts.py --write"
    ]
    regional_pin = "python3 scripts/generate-regional-baseline-source-provenance.py"
    if not manifest_sync_indices or labels.index(regional_pin) < max(manifest_sync_indices):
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
    mode.add_argument("--check", action="store_true", help="fail when release evidence is not converged")
    mode.add_argument("--self-test", action="store_true", help="test the fixed-point convergence loop")
    parser.add_argument("--max-iterations", type=int, default=DEFAULT_MAX_ITERATIONS)
    args = parser.parse_args()

    try:
        if args.self_test:
            self_test()
            print("ok release ledger evidence refresh self-test")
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
