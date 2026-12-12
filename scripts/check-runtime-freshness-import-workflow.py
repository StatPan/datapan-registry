#!/usr/bin/env python3
"""Validate the scheduled freshness import workflow security contract."""

from pathlib import Path
import sys


WORKFLOW = Path(".github/workflows/runtime-freshness-import.yml")


def main() -> int:
    text = WORKFLOW.read_text(encoding="utf-8")
    required = (
        "workflow_run:", "Runtime freshness verification", "workflow_dispatch:",
        "github.ref_name == 'main'", "github.event.workflow_run.conclusion == 'success'",
        "head_repository.full_name == github.repository",
        "head_branch == github.event.repository.default_branch",
        "group: runtime-freshness-import", "cancel-in-progress: false", "ref: main",
        "fetch-depth: 0", "persist-credentials: false", 'REFRESH_LEDGER_PARALLEL_WORKERS: "4"',
        "github.event.workflow_run.id || inputs.producer_run_id",
        "github.event.workflow_run.run_attempt",
        'args+=(--run-attempt "$PRODUCER_RUN_ATTEMPT")',
        'scripts/promote_runtime_freshness_import.py "${args[@]}"',
    )
    missing = [marker for marker in required if marker not in text]
    if missing:
        print(f"FAIL freshness import workflow contract; missing: {missing}", file=sys.stderr)
        return 1
    permissions = text.split("permissions:\n", 1)[1].split("jobs:", 1)[0]
    actual = {line.split("#", 1)[0].strip() for line in permissions.splitlines()} - {""}
    if actual != {"actions: write", "contents: write"} or any(
        marker in text for marker in ("secrets.", "gh pr ", "--force", "runtime-freshness-pr-handoff.py")
    ):
        print("FAIL freshness import workflow permissions or PR/force/secret boundary", file=sys.stderr)
        return 1
    print("ok runtime freshness import workflow (exact verification, no PR handoff)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
