"""Ordered, offline write commands shared by release refresh and the fast gate."""

from __future__ import annotations

import shlex
from dataclasses import dataclass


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


# The release-refresh tool has transaction callers which intentionally reuse
# the pinned observation plan. Only the repository-wide gate rebuilds it and
# the other separately verified artifacts. Keep the 49 ledger writes in order.
FAST_PRELUDE = (
    Command(("python3", "scripts/validate-external-checkout-refs.py")),
    Command(("python3", "scripts/generate-diagnostic-release-candidate.py")),
    Command(("python3", "scripts/generate-diagnostic-publication.py", "--write")),
    Command(("python3", "scripts/generate-health-probe-catalog.py")),
    Command(("python3", "scripts/generate-operation-assertion-policies.py")),
    Command(("python3", "scripts/generate-external-adapter-backlog.py")),
    Command(("python3", "scripts/generate-external-coverage-summary.py", "--preserve-generated-at")),
    Command(("python3", "scripts/generate-operation-observation-plan-fixtures.py")),
)

# After the operation manifest exists, the pinned compiler and completeness
# rollup consume distinct inputs/outputs. Run them together; join before
# registering the plan and finalizing release evidence in the manifest.
_plan_regen = Command(("python3", "scripts/regen-pinned-observation-plan.py"))
_plan_register = Command(("python3", "scripts/register-operation-observation-plan-artifacts.py", "--write"))
_completeness = WRITE_COMMANDS.index(Command(("python3", "scripts/generate-completeness-proof-rollup.py", "--write")))
_backlog = WRITE_COMMANDS.index(Command(("python3", "scripts/generate-coverage-backlog.py"))) + 1
FAST_WRITE_BATCHES: tuple[tuple[Command, ...], ...] = (
    *((command,) for command in (*FAST_PRELUDE, *WRITE_COMMANDS[:_completeness])),
    (WRITE_COMMANDS[_completeness], _plan_regen),
    (_plan_register,),
    *((command,) for command in WRITE_COMMANDS[_completeness + 1:_backlog]),
    (Command(("python3", "scripts/generate-operation-materialization-plan.py")),),
    (Command(("python3", "scripts/generate-institution-runtime-plan.py")),),
    *((command,) for command in WRITE_COMMANDS[_backlog:]),
)
