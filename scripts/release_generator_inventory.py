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


SYNC_MANIFEST = Command(("python3", "scripts/sync-release-manifest-artifacts.py", "--write"))
CONSUMER_COMPATIBILITY = Command(("python3", "scripts/generate-release-consumer-compatibility.py"))
REFRESH_DEPENDENT_EVIDENCE = Command(("python3", "scripts/refresh-release-ledger-evidence.py", "--write-dependent-evidence"))


WRITE_COMMANDS: tuple[Command, ...] = (
    Command(("python3", "scripts/sync-release-schema-artifacts.py", "--write")),
    SYNC_MANIFEST,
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
    Command(("python3", "scripts/generate-runtime-evidence-growth.py")),
    Command(("python3", "scripts/generate-source-report-inventory.py")),
    Command(("python3", "scripts/generate-source-runtime-evidence-rollup.py")),
    Command(("python3", "scripts/generate-source-runtime-readiness.py")),
    # Impact verifies its evidence against the manifest; remediation then reads
    # the resulting impact summary.
    SYNC_MANIFEST,
    Command(("python3", "scripts/generate-impact-plan-rollup.py")),
    Command(("python3", "scripts/generate-source-runtime-remediation-map.py")),
    Command(("python3", "scripts/generate-credential-runtime-evidence-policy.py")),
    Command(("python3", "scripts/generate-credential-runtime-collection-preflight.py")),
    Command(("python3", "scripts/generate-credential-runtime-runner-readiness.py")),
    Command(("python3", "scripts/generate-credential-runtime-receipt-collection-queue.py")),
    Command(("python3", "scripts/generate-credential-runtime-review-handoff.py")),
    Command(("python3", "scripts/generate-credential-runtime-operator-packets.py")),
    Command(("python3", "scripts/generate-credential-runtime-collection-execution-plan.py")),
    REFRESH_DEPENDENT_EVIDENCE,
    # This fixture pins the settled manifest but does not itself bind back into it.
    Command(("python3", "scripts/generate-regional-baseline-source-provenance.py")),
)


# Reconcile the downstream feedback locally: the footprint counts bytes from
# later outputs, compatibility binds the consumer decision, and the goal and
# pressure reports read each other's summaries. Do not rerun the expensive
# upstream generators or full artifact checks to settle these relationships.
DEPENDENT_WRITE_COMMANDS: tuple[Command, ...] = (
    SYNC_MANIFEST,
    Command(("python3", "scripts/generate-release-distribution-footprint.py")),
    Command(("python3", "scripts/generate-release-shard-consumer-proof.py")),
    SYNC_MANIFEST,
    # Acceptance needs current compatibility risk, while the final
    # compatibility report binds the updated acceptance artifact.
    CONSUMER_COMPATIBILITY,
    SYNC_MANIFEST,
    Command(("python3", "scripts/generate-credential-runtime-manual-review-technical-rebinding.py")),
    Command(("python3", "scripts/generate-credential-runtime-manual-review-acceptance.py")),
    SYNC_MANIFEST,
    CONSUMER_COMPATIBILITY,
    Command(("python3", "scripts/generate-credential-runtime-manual-review-acceptance-packet.py")),
    Command(("python3", "scripts/generate-release-consumer-decision.py")),
    Command(("python3", "scripts/generate-release-ledger-goal-completion-audit.py")),
    Command(("python3", "scripts/generate-release-goal-finish-preflight.py")),
    Command(("python3", "scripts/generate-release-goal-continuation-queue.py")),
    Command(("python3", "scripts/generate-release-goal-operating-contract.py")),
    Command(("python3", "scripts/generate-release-operational-pressure.py")),
    # Assembly verifies the on-disk evidence against the indexed digests.
    SYNC_MANIFEST,
    Command(("python3", "scripts/generate-release-assembly-receipt.py")),
    SYNC_MANIFEST,
    # Health excludes its own and version-decision digests; version evidence
    # must in turn bind the updated Health plan.
    Command(("python3", "scripts/generate-health-runtime-observation-plan.py")),
    SYNC_MANIFEST,
    # Generate version evidence last: it excludes only itself and must bind every
    # other finalized manifest artifact digest.
    Command(("python3", "scripts/generate-release-version-decision.py")),
    SYNC_MANIFEST,
)


def expand_write_commands(commands: tuple[Command, ...]) -> tuple[Command, ...]:
    """Enumerate actual writers, including the bounded dependent phase."""
    return tuple(
        writer
        for command in commands
        for writer in (DEPENDENT_WRITE_COMMANDS if command == REFRESH_DEPENDENT_EVIDENCE else (command,))
    )


# The release-refresh tool has transaction callers which intentionally reuse
# the pinned observation plan. Only the repository-wide gate rebuilds it and
# the other separately verified artifacts. Keep the ledger writes in order.
FAST_PRELUDE = (
    Command(("python3", "scripts/materialize-official-request-requiredness.py", "--check")),
    Command(("python3", "scripts/validate-external-checkout-refs.py")),
    Command(("python3", "scripts/generate-diagnostic-release-candidate.py")),
    Command(("python3", "scripts/generate-diagnostic-publication.py", "--write")),
    Command(("python3", "scripts/generate-health-probe-catalog.py")),
    Command(("python3", "scripts/generate-operation-assertion-policies.py")),
    Command(("python3", "scripts/generate-operation-observation-plan-fixtures.py")),
)

# The projection reads the refreshed operation manifest and runtime inputs,
# not the plan or completeness outputs. Join all three before registering
# the plan or consuming the projection in the freshness queue.
_plan_regen = Command(("python3", "scripts/regen-pinned-observation-plan.py"))
_plan_register = Command(("python3", "scripts/register-operation-observation-plan-artifacts.py", "--write"))
_completeness = WRITE_COMMANDS.index(Command(("python3", "scripts/generate-completeness-proof-rollup.py", "--write")))
_projection = WRITE_COMMANDS.index(Command(("python3", "scripts/generate-current-runtime-evidence-projection.py")))
if _projection != _completeness + 1:
    raise ValueError("review parallel generator dependencies after inventory reorder")
FAST_WRITE_BATCHES: tuple[tuple[Command, ...], ...] = (
    *((command,) for command in (*FAST_PRELUDE, *WRITE_COMMANDS[:_completeness])),
    (WRITE_COMMANDS[_completeness], _plan_regen, WRITE_COMMANDS[_projection]),
    (_plan_register,),
    *((command,) for command in WRITE_COMMANDS[_projection + 1:]),
)
