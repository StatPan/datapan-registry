# Health Coverage Inventory Refresh Handoff

`.github/workflows/health-coverage-inventory-refresh.yml` keeps the daily and
event-driven health coverage inventory observations on `main`, but it never
pushes `main` and never requests auto-merge. Inventory changes are routed as
immutable/fast-forward-only candidates through a reviewable PR.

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
- `health-coverage-inventory-observation-<run_id>` — the complete non-hidden
  staging directory above (90 days), uploaded even on validation failure so the
  observation receipt is durable and inspectable.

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

- **No change:** only the observation receipt (and artifact) is written. No
  branch, issue, or PR is created.
- **Changed:** the publisher creates a candidate commit without checking out or
  rewriting the workflow checkout, then pushes it without force to
  `automation/health-coverage-inventory-refresh`. If the branch exists, the
  candidate must be a validated fast-forward of the exact fetched remote head;
  unrelated remote changes or ambiguous history fail closed. The publisher
  opens or reuses one tracking Gira ticket and one reviewable PR against
  `main`. The PR body contains `Closes #N`, the inventory digest marker, the
  validation checks, diff digest, and review handoff.
- **Duplicate/recovery:** an existing open PR is reused only after verifying
  its exact same-repository head, base branch `main`, changed files limited to
  `data/health-coverage-inventory.json`, exact remote head SHA/inventory bytes,
  and open tracking issue in this repository. The PR-body marker alone is never
  trusted as proof. Partial failures recover idempotently: an already-pushed
  branch with matching validated bytes is reused, an existing open issue is
  reused, and a stale PR body is updated.
- **Fail closed:** multiple open PRs, multiple open tracking issues, cross-repo
  or wrong-base PRs, unexpected changed files, missing or closed tracking
  issues, stale remote heads, mismatched head/inventory bytes, or denied
  creation/update fail visibly with a sanitized failure receipt.

The workflow uses only the existing workflow `GITHUB_TOKEN` with
`contents: write`, `issues: write`, and `pull-requests: write`. It does not add
credentials, push `main`, merge, or enable auto-merge.

## Gira And Independent Review Handoff

Reviewers must inspect the exact PR head, the observation receipt, and the
inventory diff artifact before landing the change. Record an independent review
receipt; it remains mandatory even when hosted checks are green or a repository
Actions setting such as `can_approve_pull_request_reviews=true` is confirmed.
That setting is not proof that live PR checks succeeded.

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
After required checks and an independent review receipt are present, merge only
through the Gira flow (`gira ticket review <issue>`, then
`gira ticket finish <issue>`). Direct GitHub merge and auto-merge remain out of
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
