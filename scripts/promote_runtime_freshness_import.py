"""Route one verified freshness import through reviewable candidate PRs only."""

import argparse
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

SCRIPTS = str(Path(__file__).resolve().parent)
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import catalogue_verified_promotion as catalogue_promotion  # noqa: E402
from catalogue_verified_promotion import (  # noqa: E402
    GateError, REPOSITORY, SHA, api, command, digest, exact_run, git,
    member, remote_tip, require,
)
from runtime_freshness_import_proof import path_for, validate  # noqa: E402


PRODUCER = "runtime-freshness-verify.yml"
VERIFY = "verify-release.yml"
BRANCH_PREFIX = "automation/runtime-freshness-verified/"
EXACT_CHECK_JOBS = ("verify-fast", "verify", "Diagnostic candidate (pre-distribution)")
MEMBERS = {"verification.json": 32 * 1024 * 1024, "run-receipt.json": 1024 * 1024}
# Allow time for release convergence and post-admission checks. Three attempts
# at 20 minutes apply + 50 minutes exact verification leave 10 in the 220-minute job.
APPLY_TIMEOUT_SECONDS = 20 * 60
REVIEW_MARKER = re.compile(
    r"<!-- runtime-freshness-import-review run=([1-9][0-9]*) attempt=([1-9][0-9]*) "
    r"artifact=([0-9a-f]{64}) base=([0-9a-f]{40}) head=([0-9a-f]{40}) -->"
)
ISSUE_MARKER = re.compile(
    r"<!-- runtime-freshness-import-issue run=([1-9][0-9]*) attempt=([1-9][0-9]*) "
    r"artifact=([0-9a-f]{64}) base=([0-9a-f]{40}) head=([0-9a-f]{40}) -->"
)
REVIEW_MARKER_PREFIX = re.compile(r"<!--\s*runtime-freshness-import-review\s+run=([1-9][0-9]*)\b")
ISSUE_MARKER_PREFIX = re.compile(r"<!--\s*runtime-freshness-import-issue\s+run=([1-9][0-9]*)\b")
CLOSING_LINK = re.compile(
    r"(?im)^[ \t]*(?:Closes|Fixes|Resolves)[ \t]+#([1-9][0-9]*)[ \t]*$"
)
BOT_LOGIN = "github-actions[bot]"
BOT_TYPE = "Bot"
LIST_PER_PAGE = 100
MAX_LIST_PAGES = 50
ISSUE_LABELS = ("type:task", "status:in-review")
GIRA_REQUIRED_SECTIONS = (
    "Goal", "Scope", "Acceptance Criteria", "Expected Delivery", "Expected Evidence", "Doctor Impact",
)


def emit_status(status, detail=""):
    line = f"Runtime freshness import status={status}" + (f" {detail}" if detail else "")
    print(line, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write(f"### Runtime freshness import\n\n`{line}`\n")


def dispatch(workflow, ref, inputs):
    """Request one exact workflow run; tolerant of the dispatch 204 response."""
    args = ["-X", "POST", "-H", "X-GitHub-Api-Version: 2026-03-10", "-f", f"ref={ref}"]
    for name, value in inputs.items():
        args.extend(("-F" if value in {"true", "false"} else "-f", f"inputs[{name}]={value}"))
    try:
        response = api(f"actions/workflows/{workflow}/dispatches", *args)
    except json.JSONDecodeError:
        return None
    if isinstance(response, dict):
        return response.get("workflow_run_id")
    return None


def exact_release_state(branch, sha, *, dispatch_if_missing=False):
    """Observe one exact verification state without polling or sleeping.

    Returns True when the exact head passed, False when it cannot pass, and
    None while pending. The repository's upcoming async catalogue exposes the
    same helper; prefer it when present so both callers share one contract.
    """
    shared = getattr(catalogue_promotion, "exact_release_state", None)
    if callable(shared):
        return shared(branch, sha, dispatch_if_missing=dispatch_if_missing)
    listing = api(
        f"actions/workflows/{VERIFY}/runs", "-X", "GET", "-f", f"branch={branch}",
        "-f", f"head_sha={sha}", "-f", "event=workflow_dispatch",
    )
    runs = listing.get("workflow_runs") if isinstance(listing, dict) else None
    require(isinstance(runs, list), "exact_release_runs_invalid")
    if not runs:
        if not dispatch_if_missing:
            return False
        dispatch(VERIFY, branch, {"expected_head_sha": sha})
        return None
    run_id = runs[0].get("id") if isinstance(runs[0], dict) else None
    require(type(run_id) is int and run_id > 0, "exact_release_run_identity_invalid")
    run = exact_run(run_id, VERIFY, branch=branch, event="workflow_dispatch", sha=sha)
    if run.get("status") != "completed":
        return None
    if run.get("conclusion") != "success":
        return False
    jobs = api(f"actions/runs/{run_id}/attempts/{run['run_attempt']}/jobs")["jobs"]
    conclusions = {item.get("name"): item.get("conclusion") for item in jobs if isinstance(item, dict)}
    return all(conclusions.get(name) == "success" for name in EXACT_CHECK_JOBS)


def download(run_id, expected_attempt, directory):
    initial = api(f"actions/runs/{run_id}")
    event = initial.get("event")
    require(event in {"schedule", "workflow_dispatch"}, "invalid_freshness_producer_event")
    producer = exact_run(run_id, PRODUCER, branch="main", event=event)
    revision, attempt = producer.get("head_sha", ""), producer.get("run_attempt")
    require(SHA.fullmatch(revision) and type(attempt) is int and attempt > 0
            and (expected_attempt is None or expected_attempt == attempt)
            and producer.get("status") == "completed" and producer.get("conclusion") == "success",
            "freshness_producer_not_successful")
    records = api(f"actions/runs/{run_id}/artifacts?per_page=100")
    require(records["total_count"] < 100, "ambiguous_freshness_artifacts")
    matches = [item for item in records["artifacts"]
               if item["name"] == f"runtime-freshness-{run_id}-consolidated" and not item["expired"]]
    require(len(matches) == 1, "freshness_artifact_missing_or_ambiguous")
    record = matches[0]
    # The run ID survives reruns. Do not relabel an older attempt's ZIP as
    # current merely because GitHub still lists it under that run ID.
    started = producer.get("run_started_at")
    require(isinstance(started, str) and record.get("created_at", "") >= started,
            "freshness_artifact_predates_producer_attempt")
    require(0 < record["size_in_bytes"] <= sum(MEMBERS.values()), "freshness_artifact_size_invalid")
    blob = command("gh", "api", f"repos/{REPOSITORY}/actions/artifacts/{record['id']}/zip", binary=True)
    artifact_sha256 = digest(blob)
    require(len(blob) == record["size_in_bytes"] and record.get("digest") == f"sha256:{artifact_sha256}",
            "freshness_artifact_digest_mismatch")
    after = exact_run(run_id, PRODUCER, branch="main", event=event, sha=revision)
    require(after.get("run_attempt") == attempt and after.get("conclusion") == "success",
            "freshness_producer_attempt_changed")
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        require(sorted(archive.namelist()) == sorted(MEMBERS), "unexpected_freshness_artifact_members")
        for name, limit in MEMBERS.items():
            (directory / name).write_bytes(member(archive, name, limit))
    require(json.loads((directory / "run-receipt.json").read_bytes()).get("run_id") == str(run_id),
            "freshness_receipt_run_id_mismatch")
    # Only the checked GitHub API supplies producer/attempt/artifact metadata.
    # Keep the ZIP intact; the transaction independently binds both members.
    pin = {key: producer[key] for key in ("id", "run_number", "head_sha", "run_attempt", "event")}
    require(pin["id"] == run_id, "freshness_producer_id_mismatch")
    (directory / "producer.json").write_text(json.dumps(pin), encoding="utf-8")
    (directory / "meta").write_bytes(f"{record['id']}\t{record['digest']}\n".encode("ascii"))
    (directory / "receipt.zip").write_bytes(blob)
    return revision, attempt, artifact_sha256


def prepare(base, run_id, revision, attempt, artifact_sha256, directory, cli):
    git("merge-base", "--is-ancestor", revision, base)
    git("checkout", "--detach", base)
    # Run artifact checks at every fixed-point iteration, but run the slow
    # completeness unittests only once, in the exact candidate verify workflow.
    subprocess.run([
        sys.executable, "-I", "-B", "scripts/apply-runtime-freshness-import.py",
        "--report", str(directory / "verification.json"),
        "--run-receipt", str(directory / "run-receipt.json"),
        "--datapan-command", str(cli), "--producer-repository", REPOSITORY,
        "--producer-revision", revision,
        "--producer-run-url", f"https://github.com/{REPOSITORY}/actions/runs/{run_id}",
        "--fast-forward-artifact-sha256", artifact_sha256,
        "--fast-forward-run-attempt", str(attempt),
        "--producer-bundle", str(directory),
    ], check=True, timeout=APPLY_TIMEOUT_SECONDS, env={**os.environ, "REGISTRY_TEST_SKIP_COMPLETENESS_REGRESSION": "1"})
    if not git("status", "--porcelain").strip():
        return None  # Existing byte-identical admission, as checked by the transaction.
    stamp = None
    try:
        stamp = json.loads(
            Path(f"reports/runtime-freshness-import-admissions/{run_id}.json").read_text(encoding="utf-8")
        ).get("admitted_at")
    except (OSError, ValueError):
        pass
    commit_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "github-actions[bot]",
        "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
        "GIT_COMMITTER_NAME": "github-actions[bot]",
        "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
    }
    if isinstance(stamp, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", stamp):
        commit_env.update({"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
    git("add", "--", "README.md", "docs", "fixtures", "manifest.json", "reports", "schemas")
    git("commit", "-m", f"chore: import runtime freshness run {run_id}", env=commit_env)
    require(not git("status", "--porcelain").strip(), "unexpected_freshness_candidate_changes")
    head = git("rev-parse", "HEAD").strip()
    proof = git("show", f"{head}:{path_for(str(run_id)).as_posix()}", binary=True)
    admission = git("show", f"{head}:reports/runtime-freshness-import-admissions/{run_id}.json", binary=True)
    receipt = git("show", f"{head}:reports/runtime-freshness-imports/{run_id}.json", binary=True)
    require(git("show", "-s", "--format=%P", head).split() == [base], "freshness_candidate_base_mismatch")
    validate(proof, admission, receipt, expected_base=base)
    proof_record = json.loads(proof)
    require(proof_record["run_attempt"] == attempt and proof_record["artifact_sha256"] == artifact_sha256,
            "freshness_candidate_producer_mismatch")
    return head


def candidate_record(base, head, run_id, revision, attempt, artifact_sha256):
    """Collect a bounded, sanitized receipt and diff for durable review."""
    proof_bytes = git("show", f"{head}:{path_for(str(run_id)).as_posix()}", binary=True)
    admission_bytes = git("show", f"{head}:reports/runtime-freshness-import-admissions/{run_id}.json", binary=True)
    receipt_bytes = git("show", f"{head}:reports/runtime-freshness-imports/{run_id}.json", binary=True)
    validate(proof_bytes, admission_bytes, receipt_bytes, expected_base=base)
    proof = json.loads(proof_bytes)
    admission = json.loads(admission_bytes)
    receipt = json.loads(receipt_bytes)
    require(isinstance(proof, dict) and isinstance(admission, dict) and isinstance(receipt, dict),
            "freshness_candidate_receipt_invalid")
    require(proof.get("run_id") == str(run_id) and proof.get("producer_revision") == revision
            and proof.get("run_attempt") == attempt and proof.get("artifact_sha256") == artifact_sha256,
            "freshness_candidate_producer_mismatch")
    require(admission.get("run_id") == str(run_id), "freshness_candidate_admission_mismatch")
    diff_bytes = git("diff", "--binary", "--no-ext-diff", base, head, binary=True)
    numstat = git("diff", "--numstat", "--no-ext-diff", base, head)
    changed = []
    for line in numstat.splitlines():
        parts = line.split("\t")
        require(len(parts) == 3 and parts[2], "freshness_candidate_diff_invalid")
        additions, deletions, path = parts
        changed.append({
            "path": path,
            "additions": int(additions) if additions.isdigit() else None,
            "deletions": int(deletions) if deletions.isdigit() else None,
        })
    require(diff_bytes and changed, "freshness_candidate_diff_empty")
    receipt_summary = {
        key: receipt[key] for key in ("schema_version", "generated_at", "run_id", "source_id")
        if key in receipt
    }
    for key in ("inputs", "summary"):
        if isinstance(receipt.get(key), dict):
            receipt_summary[key] = receipt[key]
    run_url = admission.get("producer", {}).get("run_url") if isinstance(admission.get("producer"), dict) else None
    return {
        "run_id": str(run_id),
        "producer_revision": revision,
        "producer_run_url": run_url if isinstance(run_url, str) else "",
        "attempt": attempt,
        "artifact_sha256": artifact_sha256,
        "base": base,
        "head": head,
        "branch": BRANCH_PREFIX + head,
        "proof_path": path_for(str(run_id)).as_posix(),
        "proof_sha256": digest(proof_bytes),
        "admission_path": f"reports/runtime-freshness-import-admissions/{run_id}.json",
        "admission_sha256": digest(admission_bytes),
        "import_receipt_path": f"reports/runtime-freshness-imports/{run_id}.json",
        "import_receipt_sha256": digest(receipt_bytes),
        "admission": admission,
        "proof": proof,
        "receipt": receipt_summary,
        "diff_sha256": digest(diff_bytes),
        "changed": changed,
    }


def review_marker(record):
    return (
        f"<!-- runtime-freshness-import-review run={record['run_id']} attempt={record['attempt']} "
        f"artifact={record['artifact_sha256']} base={record['base']} head={record['head']} -->"
    )


def issue_marker(record):
    return (
        f"<!-- runtime-freshness-import-issue run={record['run_id']} attempt={record['attempt']} "
        f"artifact={record['artifact_sha256']} base={record['base']} head={record['head']} -->"
    )


def receipt_and_diff_lines(record):
    changed = record["changed"]
    added = sum(item["additions"] or 0 for item in changed)
    deleted = sum(item["deletions"] or 0 for item in changed)
    receipt_json = json.dumps(
        {"admission": record["admission"], "proof": record["proof"], "import_receipt": record["receipt"]},
        ensure_ascii=False, indent=2, sort_keys=True,
    )
    lines = [
        "## Observation receipt",
        "",
        f"- Producer revision: `{record['producer_revision']}`",
        f"- Producer run: `{record['run_id']}` ({record['producer_run_url'] or 'unknown URL'})",
        f"- Producer attempt: `{record['attempt']}`",
        f"- Artifact zip sha256: `{record['artifact_sha256']}`",
        f"- Admission: `{record['admission_path']}` (sha256 `{record['admission_sha256']}`)",
        f"- Sanitized import receipt: `{record['import_receipt_path']}` (sha256 `{record['import_receipt_sha256']}`)",
        f"- Import proof: `{record['proof_path']}` (sha256 `{record['proof_sha256']}`)",
        "",
        "```json",
        receipt_json,
        "```",
        "",
        "## Candidate diff",
        "",
        f"- Base commit: `{record['base']}`",
        f"- Candidate head: `{record['head']}`",
        f"- Diff sha256: `{record['diff_sha256']}`",
        f"- Changed files: {len(changed)} (+{added} / -{deleted} lines)",
        "",
        "| Additions | Deletions | Path |",
        "| ---: | ---: | --- |",
    ]
    for item in changed:
        additions = "-" if item["additions"] is None else str(item["additions"])
        deletions = "-" if item["deletions"] is None else str(item["deletions"])
        safe_path = item["path"].replace("|", "\\|")
        lines.append(f"| {additions} | {deletions} | `{safe_path}` |")
    return lines


def review_handoff_lines(record, *, issue_number=None):
    ticket = str(issue_number) if issue_number is not None else "<TICKET>"
    return [
        "## Review Guidance",
        "",
        "Gira's reviewer handoff reports next action `request_review` for this tracking issue. "
        "Render the actual review packet with:",
        "",
        "```sh",
        f"gira ticket review --repo {REPOSITORY} --ticket {ticket} --json",
        "```",
        "",
        "This is a reviewable candidate only. The importer never pushes `main`, never deletes the "
        "candidate branch while review or exact verification is pending, never enables auto-merge, "
        "and never merges this request. A denied, stale, unreviewed, or failed candidate cannot land.",
        "",
        f"Exact verification is requested once for candidate head `{record['head']}` through "
        "`verify-release.yml` even when GitHub-token suppression prevents push or pull-request "
        "workflow triggers. Pending verification keeps the immutable candidate branch available; "
        "it is not polled here.",
        "",
        "A native approval alone is insufficient. On the exact reviewed head, run the repository-local "
        "recorded-review gate with pinned `--repo`, `--pr`, and `--head-sha` inputs before any merge:",
        "",
        "```sh",
        f"uv run --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' python scripts/local-reviewer.py verify-merge --repo {REPOSITORY} --pr <PR> --head-sha {record['head']}",
        f"gira ticket finish {ticket} --repo {REPOSITORY} --expect-head {record['head']} --dry-run",
        f"gira ticket finish {ticket} --repo {REPOSITORY} --expect-head {record['head']} --apply",
        "```",
        "",
        "If the reviewer retained evidence JSON, also pin `--evidence <reviewer-evidence.json>` to the "
        "same reviewed head. Do not merge without an independent review receipt on this exact head and "
        "a current base; merge only through `gira ticket finish` after `verify-merge` reports APPROVED.",
    ]


def render_issue_body(record):
    return "\n".join([
        issue_marker(record),
        "",
        "## Goal",
        f"Track independent Gira review of the immutable runtime freshness import candidate for "
        f"producer run `{record['run_id']}` from base `{record['base']}` to head `{record['head']}`.",
        "",
        "## Scope",
        f"Review candidate branch `{record['branch']}` and its linked PR together with the exact proof, "
        "admission, sanitized receipt, diff, and verification evidence. Keep the candidate immutable "
        "and accept or reject it through the repository's recorded independent-review gate. This "
        "ticket does not authorize direct `main` writes, branch deletion while review is pending, "
        "auto-merge, or merging outside `gira ticket finish`.",
        "",
        "## Acceptance Criteria",
        f"- Candidate head `{record['head']}` descends directly from base `{record['base']}` and retains the exact proof, admission, receipt, and diff evidence below.",
        "- The linked review PR carries exactly one `Closes #` link to this issue and the matching runtime-freshness import markers, without duplicate requests.",
        "- Exact verification is dispatched once for this candidate head, and no direct `main` write, branch deletion, or automatic merge occurs.",
        "- The handoff requires independent recorded review verification via `scripts/local-reviewer.py verify-merge` before `gira ticket finish` dry-run and apply, all pinned to the same candidate head.",
        "",
        "## Expected Delivery",
        "Review-only candidate delivery: request Gira review with the reviewer handoff, wait for exact "
        "verification and required CI, then merge only through the pinned `gira ticket finish` gate "
        "after `local-reviewer.py verify-merge` reports APPROVED. Never enable auto-merge.",
        "",
        "## Expected Evidence",
        "- `gira ticket review` reviewer packet for this linked PR and its current candidate head.",
        "- After review, mandatory before merge: `scripts/local-reviewer.py verify-merge` APPROVED result for the recorded receipt on the exact head.",
        "- Exact verification workflow result for the immutable candidate head.",
        "- Sanitized observation receipt, admission/proof references, and candidate diff below.",
        "",
        "## Doctor Impact",
        "No Gira doctor, audit, status, workflow report, provider, branch policy, or finish behavior "
        "is changed by this tracking issue; it only records the exact candidate review handoff. Any "
        "future importer behavior change requires separate verification before merge.",
        "",
        *receipt_and_diff_lines(record),
        "",
        *review_handoff_lines(record),
        "",
    ]) + "\n"


def render_pr_body(record, issue_number):
    return "\n".join([
        review_marker(record),
        "",
        f"Runtime freshness import review candidate for run `{record['run_id']}`.",
        "",
        *receipt_and_diff_lines(record),
        "",
        *review_handoff_lines(record, issue_number=issue_number),
        "",
        f"Closes #{issue_number}",
        "",
    ]) + "\n"


def require_bot_owner(user, reason):
    require(isinstance(user, dict) and user.get("login") == BOT_LOGIN
            and user.get("type") == BOT_TYPE, reason)


def require_repository_side(side, reason):
    require(isinstance(side, dict), reason)
    repository = side.get("repo")
    require(isinstance(repository, dict) and repository.get("full_name") == REPOSITORY, reason)
    require(isinstance(side.get("ref"), str) and side["ref"], reason)
    require(isinstance(side.get("sha"), str) and SHA.fullmatch(side["sha"]), reason)


def marker_groups(record):
    return (
        record["run_id"], str(record["attempt"]), record["artifact_sha256"],
        record["base"], record["head"],
    )


def require_body_lines(record, body, reason):
    require(isinstance(body, str), reason)
    normalized = body.replace("\r\n", "\n")
    lines = {line.rstrip() for line in normalized.splitlines()}
    for expected in receipt_and_diff_lines(record):
        for line in expected.replace("\r\n", "\n").splitlines():
            if line.strip():
                require(line.rstrip() in lines, reason)
    return normalized


def validate_review_body(record, body):
    normalized = require_body_lines(record, body, "freshness_review_body_receipt_mismatch")
    markers = REVIEW_MARKER.findall(normalized)
    require(markers == [marker_groups(record)], "freshness_review_body_marker_mismatch")
    links = CLOSING_LINK.findall(normalized)
    require(len(links) == 1, "freshness_review_body_closing_link_invalid")
    return int(links[0])


def markdown_section(body, heading):
    """Mirror Gira's level-two markdown section extraction."""
    target = heading.strip().lower()
    in_section = False
    lines = []
    for line in body.splitlines():
        trimmed = line.strip()
        if trimmed.startswith("## "):
            if in_section:
                break
            in_section = trimmed[3:].strip().lower() == target
            continue
        if in_section:
            lines.append(line)
    return "\n".join(lines).strip()


def markdown_list_items(section):
    items = []
    for line in section.splitlines():
        trimmed = line.strip()
        for prefix in ("- [ ] ", "- [x] ", "- [X] ", "* [ ] ", "* [x] ", "* [X] ", "- ", "* "):
            if trimmed.startswith(prefix):
                item = trimmed[len(prefix):].strip()
                if item and item.casefold() != "_no response_":
                    items.append(item)
                break
    return items


def require_gira_issue_structure(body):
    for heading in GIRA_REQUIRED_SECTIONS:
        section = markdown_section(body, heading)
        require(section and section.casefold() != "_no response_",
                "freshness_tracking_issue_gira_readiness_invalid")
        if heading in {"Acceptance Criteria", "Expected Evidence"}:
            require(markdown_list_items(section),
                    "freshness_tracking_issue_gira_readiness_invalid")


def issue_label_names(row):
    labels = row.get("labels")
    require(isinstance(labels, list), "freshness_tracking_issue_labels_invalid")
    names = []
    for item in labels:
        require(isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip(),
                "freshness_tracking_issue_labels_invalid")
        names.append(item["name"].strip())
    return names


def require_gira_issue_labels(row):
    names = issue_label_names(row)
    type_labels = [name for name in names if name.casefold().startswith("type:")]
    status_labels = [name for name in names if name.casefold().startswith("status:")]
    require(type_labels == ["type:task"] and status_labels == ["status:in-review"]
            and all(label in names for label in ISSUE_LABELS),
            "freshness_tracking_issue_labels_invalid")


def validate_issue_body(record, body):
    normalized = require_body_lines(record, body, "freshness_tracking_issue_receipt_mismatch")
    markers = ISSUE_MARKER.findall(normalized)
    require(markers == [marker_groups(record)], "freshness_tracking_issue_marker_mismatch")
    require_gira_issue_structure(normalized)
    return normalized


def validate_issue_row(row, record):
    require(isinstance(row, dict), "freshness_tracking_issue_invalid")
    require("pull_request" not in row, "freshness_tracking_issue_is_pull_request")
    number = row.get("number")
    require(type(number) is int and number > 0, "freshness_tracking_issue_invalid")
    require(str(row.get("state") or "").lower() == "open", "freshness_tracking_issue_not_open")
    require_bot_owner(row.get("user"), "freshness_tracking_issue_untrusted_owner")
    require_gira_issue_labels(row)
    validate_issue_body(record, row.get("body"))
    return {
        "number": number,
        "url": row.get("html_url") if isinstance(row.get("html_url"), str) else "",
    }


def api_list_all(path, *args):
    """Read increasing pages until a short page; fail closed on malformed/capped history."""
    rows = []
    seen_numbers = set()
    for page in range(1, MAX_LIST_PAGES + 1):
        page_rows = api(
            path, *args, "-F", f"per_page={LIST_PER_PAGE}", "-F", f"page={page}",
        )
        require(isinstance(page_rows, list) and len(page_rows) <= LIST_PER_PAGE,
                "freshness_list_page_invalid")
        require(all(isinstance(row, dict) for row in page_rows), "freshness_list_page_invalid")
        for row in page_rows:
            number = row.get("number")
            require(type(number) is int and number > 0, "freshness_list_row_invalid")
            require(number not in seen_numbers, "freshness_list_row_duplicate")
            seen_numbers.add(number)
        rows.extend(page_rows)
        if len(page_rows) < LIST_PER_PAGE:
            return rows
    raise GateError("freshness_list_pagination_limit_exceeded")


def issue_rows():
    return api_list_all("issues", "-X", "GET", "-f", "state=all")


def find_tracking_issue(record):
    rows = issue_rows()
    matches = []
    for row in rows:
        if not isinstance(row, dict):
            raise GateError("freshness_issue_list_invalid")
        body = row.get("body") if isinstance(row.get("body"), str) else ""
        prefixes = [value for value in ISSUE_MARKER_PREFIX.findall(body) if value == record["run_id"]]
        if prefixes:
            matches.append(row)
    require(len(matches) <= 1, "freshness_tracking_issue_ambiguous")
    if not matches:
        return None
    return validate_issue_row(matches[0], record)


def require_tracking_issue(record, issue_number):
    rows = issue_rows()
    matches = [row for row in rows if isinstance(row, dict) and row.get("number") == issue_number]
    require(len(matches) == 1, "freshness_linked_issue_missing_or_ambiguous")
    return validate_issue_row(matches[0], record)


def ensure_tracking_issue(record):
    existing = find_tracking_issue(record)
    if existing is not None:
        return existing
    title = f"Review runtime freshness import run {record['run_id']}"
    body = render_issue_body(record)
    label_args = []
    for label in ISSUE_LABELS:
        label_args.extend(("-f", f"labels[]={label}"))
    issue = api(
        "issues", "-X", "POST", "-f", f"title={title}", "-f", f"body={body}", *label_args,
    )
    require(isinstance(issue, dict), "freshness_tracking_issue_create_failed")
    require(isinstance(issue.get("number"), int) and issue["number"] > 0,
            "freshness_tracking_issue_create_failed")
    return validate_issue_row(issue, record)


def create_review_pr(record, issue_number):
    title = f"Review runtime freshness import run {record['run_id']}"
    body = render_pr_body(record, issue_number)
    pr = api(
        "pulls", "-X", "POST", "-f", f"head={record['branch']}", "-f", "base=main",
        "-f", f"title={title}", "-f", f"body={body}",
    )
    require(isinstance(pr, dict) and type(pr.get("number")) is int and pr["number"] > 0,
            "freshness_review_pr_create_failed")
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    require(head.get("sha") == record["head"] and head.get("ref") == record["branch"]
            and base.get("ref") in {None, "main"} and pr.get("state") in {None, "open"},
            "freshness_review_pr_head_mismatch")
    return pr["number"]


def stale_review_error(detail):
    return GateError(
        "stale_candidate_review_request: " + detail
        + " No exact-check dispatch or main write was performed. Recovery: review and close the "
          "stale PR (and optionally its tracking issue), then start a NEW runtime-freshness-verify "
          "producer run with a different run ID and run this import with that new run ID against "
          "current main. Do not retry the same run ID: a closed-unmerged request remains rejected "
          "and must not be silently overridden. Tracking-issue lookup is keyed by run ID, so the old "
          "issue does not block a new producer run."
    )


def require_main_current(expected_base, detail):
    actual = remote_tip()
    if actual != expected_base:
        raise stale_review_error(
            f"{detail}; expected main tip {expected_base}, observed {actual}."
        )


def require_branch_tip(branch, expected_head):
    actual = remote_tip(f"refs/heads/{branch}")
    if actual != expected_head:
        raise GateError(
            f"candidate_branch_tip_mismatch: branch {branch} tip is {actual or 'missing'}, "
            f"expected {expected_head}. No exact-check dispatch or main write was performed. "
            "Inspect or restore the immutable candidate branch; if its review request was rejected or "
            "the branch cannot be restored, close it and start a NEW producer run with a different run ID."
        )


def find_review_request(run_id, attempt, artifact_sha256, expected_base, expected_head, expected_branch):
    rows = api_list_all("pulls", "-X", "GET", "-f", "state=all", "-f", "base=main")
    matches = []
    for row in rows:
        body = row.get("body") if isinstance(row.get("body"), str) else ""
        head = row.get("head") if isinstance(row.get("head"), dict) else {}
        prefix_runs = [
            value for value in REVIEW_MARKER_PREFIX.findall(body) if value == str(run_id)
        ]
        full_markers = [
            item for item in REVIEW_MARKER.finditer(body) if item.group(1) == str(run_id)
        ]
        if prefix_runs:
            require(len(full_markers) == 1, "freshness_review_request_marker_invalid")
            matches.append((row, full_markers[0]))
        elif head.get("ref") == expected_branch:
            raise GateError("freshness_review_request_identity_mismatch")
    require(len(matches) <= 1, "freshness_review_request_ambiguous")
    if not matches:
        return None
    row, marker = matches[0]
    require(marker.group(2) == str(attempt) and marker.group(3) == artifact_sha256,
            "freshness_review_request_identity_mismatch")
    number = row.get("number")
    state = str(row.get("state") or "").lower()
    merged = row.get("merged_at") is not None
    require(type(number) is int and number > 0 and state in {"open", "closed"},
            "freshness_review_request_invalid")
    require_bot_owner(row.get("user"), "freshness_review_request_untrusted_owner")
    head = row.get("head") if isinstance(row.get("head"), dict) else {}
    base = row.get("base") if isinstance(row.get("base"), dict) else {}
    require_repository_side(head, "freshness_review_request_repository_mismatch")
    require_repository_side(base, "freshness_review_request_repository_mismatch")
    require(base.get("ref") == "main", "freshness_review_request_base_ref_mismatch")
    require(marker.group(5) == head["sha"], "freshness_review_request_identity_mismatch")
    require(head["ref"] == BRANCH_PREFIX + head["sha"], "freshness_review_request_branch_mismatch")
    if state == "open":
        require(not merged, "freshness_review_request_invalid")
        if marker.group(4) != base["sha"]:
            if (base["sha"] == expected_base and head["sha"] == expected_head
                    and head["ref"] == expected_branch):
                raise GateError("freshness_review_request_identity_mismatch")
            raise stale_review_error(
                f"open review PR #{number} marker base {marker.group(4)} differs from PR base "
                f"{base['sha']} and prepared base {expected_base}."
            )
        if (base["sha"] != expected_base or head["sha"] != expected_head
                or head["ref"] != expected_branch):
            raise stale_review_error(
                f"open review PR #{number} targets base {base['sha']} head {head['sha']} "
                f"branch {head['ref']}, but the prepared candidate is base {expected_base} "
                f"head {expected_head} branch {expected_branch}."
            )
    else:
        require(marker.group(4) == base["sha"], "freshness_review_request_identity_mismatch")
    return {
        "number": number,
        "state": state,
        "merged": merged,
        "head": head["sha"],
        "branch": head["ref"],
        "base": base["sha"],
        "url": row.get("html_url") if isinstance(row.get("html_url"), str) else "",
        "body": body,
    }


def validate_matched_review(record, existing):
    issue_number = validate_review_body(record, existing["body"])
    issue = require_tracking_issue(record, issue_number)
    require_branch_tip(existing["branch"], existing["head"])
    require_main_current(record["base"], f"before exact-check dispatch for PR #{existing['number']}")
    return issue


def handoff_exact_check(branch, head):
    state = exact_release_state(branch, head, dispatch_if_missing=True)
    require(state is not False, "exact_release_validation_failed")
    return state


def promote(run_id, revision, attempt, artifact_sha256, directory, cli):
    for _ in range(3):
        git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
        base = git("rev-parse", "origin/main").strip()
        head = prepare(base, run_id, revision, attempt, artifact_sha256, directory, cli)
        if head is None:
            print(f"Run {run_id} already admitted on {base}")
            emit_status("admitted", f"run={run_id} base={base}")
            return "admitted"
        branch = BRANCH_PREFIX + head
        existing = find_review_request(
            run_id, attempt, artifact_sha256, base, head, branch,
        )
        if existing is not None:
            if existing["state"] == "closed":
                require(existing["merged"], "candidate_pr_rejected_not_merged")
                raise GateError("candidate_pr_merged_without_admission")
            record = candidate_record(base, head, run_id, revision, attempt, artifact_sha256)
            issue = validate_matched_review(record, existing)
            state = handoff_exact_check(branch, head)
            emit_status(
                "pending-review",
                f"run={run_id} issue=#{issue['number']} pr=#{existing['number']} "
                f"head={head} base={base} exact_release={'complete' if state is True else 'pending'} reused=true",
            )
            return "pending-review"
        if remote_tip() != base:
            print("Main advanced; rebuilding and re-verifying from current main", flush=True)
            continue
        record = candidate_record(base, head, run_id, revision, attempt, artifact_sha256)
        git("push", "origin", f"{head}:refs/heads/{branch}")
        require_branch_tip(branch, head)
        require_main_current(base, f"after pushing candidate branch {branch}")
        issue = ensure_tracking_issue(record)
        require_main_current(base, f"after ensuring tracking issue #{issue['number']}")
        pr_number = create_review_pr(record, issue["number"])
        require_main_current(base, f"after opening review request PR #{pr_number}")
        state = handoff_exact_check(branch, head)
        emit_status(
            "pending-review",
            f"run={run_id} issue=#{issue['number']} pr=#{pr_number} head={head} base={base} "
            f"exact_release={'complete' if state is True else 'pending'}",
        )
        return "pending-review"
    raise GateError("main_kept_moving_during_freshness_import")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--run-attempt", type=int)
    parser.add_argument("--datapan", type=Path, required=True)
    args = parser.parse_args()
    try:
        require(args.run_id > 0 and (args.run_attempt is None or args.run_attempt > 0), "invalid_freshness_run_identity")
        with tempfile.TemporaryDirectory(prefix="datapan-freshness-promotion-") as directory:
            root = Path(directory)
            revision, attempt, artifact_sha256 = download(args.run_id, args.run_attempt, root)
            promote(args.run_id, revision, attempt, artifact_sha256, root, args.datapan.resolve())
    except (GateError, OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        detail = " ".join(str(exc).split()) or type(exc).__name__
        print(f"FAIL runtime freshness promotion: {exc}", file=sys.stderr)
        try:
            emit_status("failed", f"reason={detail}")
        except OSError:
            pass
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
