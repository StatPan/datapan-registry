# Health Coverage Inventory Refresh Handoff

`.github/workflows/health-coverage-inventory-refresh.yml` keeps the daily and
event-driven health coverage inventory observations on `main`, but it never
pushes `main` and never requests auto-merge. Inventory changes are routed as
immutable candidate branches through a reviewable PR.

## Staging, Artifacts, And Receipt

Observation staging is a non-hidden runner-temp directory,
`${RUNNER_TEMP}/health-coverage-inventory-observation/`. It contains:

- `baseline.json` — the checked-in inventory preserved before regeneration;
- `observation-receipt.json` — the sanitized durable observation receipt;
- `inventory.diff` — the generated diff, when the inventory changed.

The workflow retains two separate artifacts:

- `health-coverage-inventory-<run_id>` — the original single-file validated
  `data/health-coverage-inventory.json` artifact (14 days), uploaded only when
  the regeneration/validation step passed. A failed validation never uploads
  an unvalidated inventory as this artifact.
- `health-coverage-inventory-observation-<run_id>-<run_attempt>` — the
  complete non-hidden staging directory above (90 days), uploaded even on
  validation failure so the observation receipt is durable and inspectable.
  Including the run attempt keeps retries of the same workflow run distinct.

The receipt is `datapan.health-coverage-inventory-observation.v1` JSON. It
records run identity and attempt, trigger event, source ref/commit, observation
time, generated and baseline digests, registry timestamps, validation status,
exit code, checks, results, and either a changed diff descriptor or an explicit
`no_change` result. Error fields are sanitized and never include raw stderr,
tokens, credentials, or URLs with embedded credentials.

A validation failure still writes a sanitized failure receipt with
`change.status = validation_failed` and `publication.action = failed` before the
job exits nonzero. Missing baseline inventory, missing generated inventory, or
missing validation evidence also fails closed with a failure receipt.

## Validation And Publishing Rules

The workflow sets up Python 3.12 and uv with stock runner actions, creates a
project virtual environment with `uv venv --python 3.12 .venv`, and runs
`.venv/bin/python` rather than a global `python3`. `OBSERVATION_DIR` is
step-scoped from `runner.temp` so failure-path publisher and summary steps see
the same non-hidden staging directory without relying on job-level
`runner.temp` availability.

The original generation and validation flow is preserved: the URL ratchet
check, `generate-health-coverage-inventory.py --write --assert-gates`, the
matching `--check --assert-gates` verification, and restoration of the LFS
registry pointer. The validation run block explicitly disables inherited
`errexit` while recording per-check exit codes, so all-success produces exit 0
with `generate_write_exit_code=0` and `generate_check_exit_code=0`, while each
failure records the failing code and marks skipped checks as `125`. The
baseline inventory is copied before regeneration so a failed refresh cannot
replace the last known good inventory. The generated inventory bytes are never
rewritten by the publisher.

The candidate branch is immutable and derived from the exact observed source
and inventory digest:
`automation/health-coverage-inventory-refresh-<main-sha12>-<inventory-sha12>`.
The publisher never force-pushes, force-with-lease-updates, or rewrites an
existing candidate branch.

- **No change:** only the observation receipt (and artifact) is written when no
  open automation PR exists; `publication.action = none`. If one verified stale
  open automation PR exists, the publisher closes it with a review-invalidated
  comment and records `publication.action = superseded_pr`,
  `review_invalidated = true`, and the superseded PR reference. It does not
  create a branch, issue, or PR. Unrelated PRs are never closed. Unverifiable
  ownership, multiple open automation PRs, or a current-`main` mismatch fail
  closed with a failure receipt instead of closing anything.
- **Changed:** the publisher requires the observed source SHA to equal the
  local checked-out `main` HEAD and the remote `origin/main` head. It builds a
  candidate commit whose parent is the current `main` HEAD without checking out
  or rewriting the workflow checkout, and verifies
  `git merge-base --is-ancestor <source-sha> <candidate-sha>`, the exact
  inventory bytes, and only the inventory file changed. It pushes without force
  only when the immutable candidate branch is absent; an existing candidate
  branch is reused only after verifying its remote bytes, commit identity,
  ancestry, and changed files. Partial failures therefore recover idempotently:
  an already-pushed candidate commit with matching validated bytes is reused,
  an existing open tracking issue is reused, and a new PR is created only after
  exact read-back verification. Tracking issues are opened with Gira-compatible
  `## Goal`, `## Scope`, `## Acceptance Criteria`, `## Expected Evidence`,
  `## Doctor Impact`, `## Expected Delivery`, and `## Review Guidance` sections
  plus the `type:task` and `status:ready` labels, so installed Gira
  `ticket handoff --role reviewer --json` reports readiness `ready` and next
  action `request_review` rather than `needs_refinement`. Reusing a tracking
  issue requires those unique non-empty Gira sections, a recognized type label,
  one active lifecycle status label (`status:ready`, `status:in-progress`, or
  `status:in-review`), and a well-formed lifecycle block when one is present.
  A stripped or malformed issue fails reuse without creating a duplicate issue;
  verified stale-PR supersession still uses the author, marker, title, and open
  issue ownership proof so cleanup is not blocked by degraded Gira metadata.
- **Reused PR artifact refresh:** when recovery reuses an already verified open
  candidate PR, the publisher refreshes the managed artifact block to the latest
  observation run ID, run attempt, and
  `health-coverage-inventory-observation-<run_id>-<run_attempt>` receipt/diff
  artifact name, preserving human text
  outside the block and unrecognized human lines inside it. Ownership is
  revalidated immediately before the body update and after read-back; a
  malformed block, denied edit, invalid tracking issue, or body read-back
  mismatch fails closed with a failure receipt and never claims a successful
  refresh.
- **Source or inventory change while a PR is open:** the existing automation PR
  is first verified as owned by this automation, then closed with a
  review-invalidated comment. A fresh immutable candidate branch for the latest
  observed source and inventory is pushed and a replacement PR is opened. The
  old branch is preserved unchanged, and the new candidate includes the exact
  latest source at or below its merge base. Review of the old head is invalid.
- **Verified ownership:** before reusing or superseding an open automation PR,
  the publisher verifies it is in the same repository, targets `main`, has this
  automation's exact branch prefix and PR title, is authored by GitHub's
  Actions bot using the real `gh` JSON shape
  `{"is_bot": true, "login": "app/github-actions"}` (also accepting qualified
  `github-actions[bot]`, or unqualified `github-actions` only with positive
  `is_bot: true`; arbitrary actors and ambiguous unqualified human logins are
  rejected), changes only
  `data/health-coverage-inventory.json`, matches its exact remote head SHA, has
  a `github-actions[bot]` Git commit author and committer identity, has exactly
  one PR-body digest marker matching the actual remote inventory bytes (never
  trusting the marker alone), has a single `Closes #N` reference to an open
  tracking issue in this repository, and has no ambiguous open automation PRs.
  The tracking issue itself must also be authored by the Actions bot and carry
  exactly one stable automation tracking marker in its body. A same-title issue
  or PR controlled by another actor, or a same-title issue without the tracking
  marker, is rejected without reuse or closure.
- **Fail closed:** multiple open automation PRs, multiple open tracking issues,
  cross-repo or wrong-base PRs, wrong PR or issue author, missing/ambiguous
  tracking issue marker, wrong changed files, wrong Git commit identity,
  missing/ambiguous/mismatched PR marker, closed tracking issues, stale remote
  heads, current-`main` mismatch/races, unexpected branch contents, or denied
  creation/update/close fail visibly with a sanitized failure receipt. An
  unfiltered `gh pr list --limit 100` scan that returns a full page fails closed
  instead of assuming no older open automation request exists.

The Publisher PR body contains `Closes #N`, the inventory digest marker, the
validation checks, diff digest, immutable candidate head, review commands, and
the suppressed-check operator command. The workflow uses only the existing
workflow `GITHUB_TOKEN` with `contents: write`, `issues: write`, and
`pull-requests: write`. It does not add credentials, push `main`, merge, or
enable auto-merge.

## Gira And Independent Review Handoff

Reviewers must inspect the exact PR head, the observation receipt, and the
inventory diff artifact before landing the change. The independent review
receipt remains mandatory even when hosted checks are green or a repository
Actions setting such as `can_approve_pull_request_reviews=true` is confirmed.
That setting is not proof that live PR checks succeeded.

Native GitHub approval alone is not sufficient. The required merge gate is
`scripts/local-reviewer.py verify-merge` against the exact PR and exact head,
with the exact independent review evidence. Use the concrete reviewed values,
never a stale head:

```bash
scripts/local-reviewer.py verify-merge \
  --repo StatPan/datapan-registry \
  --pr <pr-number> \
  --head-sha <exact-reviewed-head-sha> \
  --evidence <independent-review-evidence.json>
```

Pin the exact Gira review, preview the finish, and only then apply after
checking that the preview and independent evidence match that same head:

```bash
gira ticket review <issue-number> \
  --repo StatPan/datapan-registry \
  --pr <pr-number> \
  --diff-summary
gira ticket finish <issue-number> --repo StatPan/datapan-registry --expect-head <exact-reviewed-head-sha> --dry-run
gira ticket finish <issue-number> --repo StatPan/datapan-registry --expect-head <exact-reviewed-head-sha> --apply
```

Do not substitute native GitHub approval for the independent review receipt,
do not skip the `--dry-run` preview, and do not apply against a superseded head
or candidate branch. After a source or inventory change supersedes a PR, review
the replacement candidate from scratch.

**Workflow token limitation:** GitHub suppresses new `push` and `pull_request`
workflow runs created by `GITHUB_TOKEN` (only `workflow_dispatch` and
`repository_dispatch` are exempt). Do not add a PAT, GitHub App token, or other
credential to bypass that limitation. Instead, after verifying the same-repo
candidate branch and exact head, an operator can explicitly dispatch the
existing supported check:

```bash
gh workflow run verify-release.yml \
  --ref <verified same-repo candidate branch> \
  -f expected_head_sha=<exact head>
```

This workflow does not dispatch it and does not need extra permissions for it.
After required checks, the exact-head `scripts/local-reviewer.py verify-merge`
result, and the independent review receipt are present, merge only through the
pinned Gira flow above. Direct GitHub merge and auto-merge remain out of
policy.

## Offline Verification

The publisher is tested without network access, live `gh` calls, or repository
metadata redirection using isolated temporary Git repositories, a real local
bare `origin` remote, and mocked GitHub:

```bash
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.12 \
  --with jsonschema --with PyYAML==6.0.2 python -m unittest \
  tests/test_health_coverage_inventory_refresh.py
```

The focused test is included in `scripts/verify-fast.py` `BOUNDED_UNITS` next to
`tests/test_generate_health_coverage_inventory.py`.
