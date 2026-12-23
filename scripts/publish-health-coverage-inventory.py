#!/usr/bin/env python3
"""Record a health-coverage observation and route changes through a reviewed PR.

Every run writes a durable, sanitized observation receipt into staging
(run/source/time, digests, validation status, and diff or no-change state).
Only a changed inventory creates or advances a candidate branch, tracking
issue, and pull request for independent Gira review. Publishing never pushes
main, never rewrites a remote branch, and never requests auto-merge.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

SCHEMA_VERSION = "datapan.health-coverage-inventory-observation.v1"
DEFAULT_BRANCH = "automation/health-coverage-inventory-refresh"
PR_TITLE = "[ops] Refresh health coverage inventory"
ISSUE_TITLE = "[ops] Health coverage inventory refresh change request"
PR_MARKER_TEMPLATE = "<!-- datapan-health-coverage-inventory:v1 sha256={digest} -->"
CLOSE_REF_RE = re.compile(r"\b(?:Closes|Fixes|Resolves)\s+#([1-9][0-9]*)\b", re.IGNORECASE)
SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
DEFAULT_RECEIPT = pathlib.Path("observation-receipt.json")
DEFAULT_DIFF = pathlib.Path("inventory.diff")
PR_JSON_FIELDS = (
    "number,url,headRefOid,headRefName,baseRefName,isCrossRepository,"
    "headRepository,body,title,files"
)
ISSUE_JSON_FIELDS = "number,title,state,url,body"
SUMMARY_KEYS = (
    "total_registered_entries",
    "data_go_kr_datasets",
    "other_registered_sources",
    "health_probed_entries",
    "unprobed_entries",
    "health_coverage_percent",
)


class PublishError(RuntimeError):
    """Raised when an observation cannot be recorded or routed safely."""


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sanitize_error(value: Any) -> str:
    """Return a bounded, secret-safe error string without raw stderr."""
    text = " ".join(str(value or "").split())
    text = re.sub(r"https?://[^/\s@]+@", "https://[redacted]@", text)
    text = re.sub(
        r"(?i)(authorization\s*:\s*(?:bearer|token|basic)\s+)\S+",
        r"\1[redacted]",
        text,
    )
    text = re.sub(
        r"(?i)\b((?:access[_-]?)?token|secret|password|passwd|credential|api[_-]?key)\s*[=:]\s*\S+",
        r"\1=[redacted]",
        text,
    )
    text = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b", "[redacted-token]", text)
    if len(text) > 240:
        text = text[:237] + "..."
    return text or "unknown_failure"


def ensure_safe_branch(branch: str) -> str:
    if (
        not isinstance(branch, str)
        or not branch
        or branch in {"main", "master", "HEAD"}
        or not SAFE_BRANCH_RE.fullmatch(branch)
        or ".." in branch
        or "//" in branch
        or branch.endswith(("/", "."))
    ):
        raise PublishError(f"refusing unsafe automation branch: {branch!r}")
    return branch


def run_gh(args: Sequence[str], *, input_text: str | None = None) -> str:
    """Run one GitHub CLI command; failures include no raw stderr."""
    try:
        result = subprocess.run(
            ["gh", *args],
            input=input_text,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
        )
    except OSError as exc:
        raise PublishError(f"gh {' '.join(str(a) for a in args[:2])} could not run ({exc.__class__.__name__})") from exc
    if result.returncode:
        raise PublishError(f"gh {' '.join(str(a) for a in args[:2])} failed (exit {result.returncode})")
    return result.stdout.strip()


def gh(args: Sequence[str], *, input_text: str | None = None) -> str:
    return run_gh(args, input_text=input_text)


def run_git_bytes(
    root: pathlib.Path,
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
) -> bytes:
    merged_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=root,
            text=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            env=merged_env,
        )
    except OSError as exc:
        raise PublishError(f"git {args[0]} could not run ({exc.__class__.__name__})") from exc
    if result.returncode:
        raise PublishError(f"git {' '.join(str(a) for a in args[:2])} failed (exit {result.returncode})")
    return result.stdout


def run_git(
    root: pathlib.Path,
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    return run_git_bytes(root, args, env=env).decode("utf-8", errors="replace")


def parse_url_number(url: str, kind: str) -> int:
    match = re.search(rf"/{kind}/([1-9][0-9]*)(?:[/?#]|$)", str(url or "").strip())
    if not match:
        raise PublishError(f"gh returned no {kind} number in URL")
    return int(match.group(1))


def load_json_value(path: pathlib.Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PublishError(f"invalid {label} JSON") from exc
    if not isinstance(value, dict):
        raise PublishError(f"{label} must contain a JSON object")
    return value


def resolve_path(root: pathlib.Path, value: pathlib.Path | str) -> pathlib.Path:
    candidate = pathlib.Path(value)
    if candidate.is_absolute():
        return candidate.resolve()
    return (root / candidate).resolve()


def display_path(path: pathlib.Path, root: pathlib.Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name


def safe_read(path: pathlib.Path) -> bytes | None:
    try:
        if path.is_file():
            return path.read_bytes()
    except OSError:
        return None
    return None


def inventory_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    return {
        "schema_version": payload.get("schema_version"),
        "inventory_version": payload.get("inventory_version"),
        "generated_at": payload.get("generated_at"),
        "registry_recorded_at": payload.get("registry_recorded_at"),
        "summary": {key: summary.get(key) for key in SUMMARY_KEYS if key in summary},
    }


def render_diff(baseline_bytes: bytes, generated_bytes: bytes, label: str) -> bytes:
    baseline_text = baseline_bytes.decode("utf-8", errors="replace")
    generated_text = generated_bytes.decode("utf-8", errors="replace")
    lines = difflib.unified_diff(
        baseline_text.splitlines(keepends=True),
        generated_text.splitlines(keepends=True),
        fromfile=f"a/{label} (baseline)",
        tofile=f"b/{label} (generated)",
    )
    return "".join(lines).encode("utf-8")


def validation_block(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "status": str(args.validation_status),
        "exit_code": int(args.validation_exit_code),
        "checks": [str(item) for item in args.validation_check],
        "results": [str(item) for item in args.validation_result],
    }


def receipt_identity(
    *,
    root: pathlib.Path,
    inventory_path: pathlib.Path,
    baseline_path: pathlib.Path,
    args: argparse.Namespace,
    observed_at: str,
) -> dict[str, Any]:
    inventory = safe_read(inventory_path)
    baseline = safe_read(baseline_path)
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": str(args.run_id),
        "run_attempt": str(args.run_attempt),
        "event": args.event_name,
        "source": {"event": args.event_name, "ref": args.source_ref, "sha": args.source_sha},
        "observed_at": observed_at,
        "generated_at": None,
        "registry_recorded_at": args.registry_recorded_at or "",
        "inventory": {
            "path": display_path(inventory_path, root),
            "sha256": sha256_bytes(inventory) if inventory is not None else None,
            "bytes": len(inventory) if inventory is not None else None,
            "baseline_sha256": sha256_bytes(baseline) if baseline is not None else None,
            "baseline_bytes": len(baseline) if baseline is not None else None,
            "schema_version": None,
            "inventory_version": None,
            "generated_at": None,
            "registry_recorded_at": None,
            "summary": None,
            "baseline_summary": None,
        },
        "validation": validation_block(args),
        "change": {"status": "not_evaluated", "changed": None, "diff": {"status": "not_evaluated"}},
        "publication": {
            "mode": "reviewed_change_request",
            "repository": args.repo,
            "branch": args.branch,
            "auto_merge": False,
            "push_main": False,
            "action": "none",
            "reason": "",
            "pr_number": None,
            "pr_url": None,
            "issue_number": None,
            "issue_url": None,
            "commit_sha": None,
            "error": None,
        },
    }


def build_failure_receipt(
    *,
    root: pathlib.Path,
    inventory_path: pathlib.Path,
    baseline_path: pathlib.Path,
    args: argparse.Namespace,
    observed_at: str,
    reason: str,
    change_status: str = "not_published",
) -> dict[str, Any]:
    receipt = receipt_identity(
        root=root,
        inventory_path=inventory_path,
        baseline_path=baseline_path,
        args=args,
        observed_at=observed_at,
    )
    safe_reason = sanitize_error(reason)
    receipt["change"] = {
        "status": change_status,
        "changed": None,
        "diff": {"status": "not_evaluated", "reason": safe_reason},
    }
    receipt["publication"].update({
        "action": "failed",
        "reason": safe_reason,
        "error": safe_reason,
    })
    return receipt


def build_receipt(
    *,
    root: pathlib.Path,
    inventory_path: pathlib.Path,
    baseline_path: pathlib.Path,
    diff_path: pathlib.Path,
    args: argparse.Namespace,
    observed_at: str,
) -> dict[str, Any]:
    ensure_safe_branch(args.branch)
    generated_bytes = inventory_path.read_bytes()
    baseline_bytes = baseline_path.read_bytes()
    generated_meta = inventory_metadata(load_json_value(inventory_path, "generated inventory"))
    baseline_meta = inventory_metadata(load_json_value(baseline_path, "baseline inventory"))
    changed = generated_bytes != baseline_bytes
    inventory_rel = display_path(inventory_path, root)
    diff_rel = diff_path.name

    if changed:
        diff_bytes = render_diff(baseline_bytes, generated_bytes, inventory_rel)
        diff_path.parent.mkdir(parents=True, exist_ok=True)
        diff_path.write_bytes(diff_bytes)
        diff_info: dict[str, Any] = {
            "status": "changed",
            "path": diff_rel,
            "sha256": sha256_bytes(diff_bytes),
            "bytes": len(diff_bytes),
        }
        change_status = "changed"
    else:
        if diff_path.exists():
            diff_path.unlink()
        diff_info = {
            "status": "no_change",
            "reason": "generated inventory bytes match the preserved baseline inventory",
        }
        change_status = "no_change"

    receipt = receipt_identity(
        root=root,
        inventory_path=inventory_path,
        baseline_path=baseline_path,
        args=args,
        observed_at=observed_at,
    )
    receipt.update({
        "generated_at": generated_meta.get("generated_at"),
        "registry_recorded_at": args.registry_recorded_at or generated_meta.get("registry_recorded_at") or "",
        "inventory": {
            "path": inventory_rel,
            "sha256": sha256_bytes(generated_bytes),
            "bytes": len(generated_bytes),
            "baseline_sha256": sha256_bytes(baseline_bytes),
            "baseline_bytes": len(baseline_bytes),
            "schema_version": generated_meta.get("schema_version"),
            "inventory_version": generated_meta.get("inventory_version"),
            "generated_at": generated_meta.get("generated_at"),
            "registry_recorded_at": generated_meta.get("registry_recorded_at"),
            "summary": generated_meta.get("summary"),
            "baseline_summary": baseline_meta.get("summary"),
        },
        "change": {
            "status": change_status,
            "changed": changed,
            "diff": diff_info,
        },
        "publication": {
            "mode": "reviewed_change_request",
            "repository": args.repo,
            "branch": args.branch,
            "auto_merge": False,
            "push_main": False,
            "action": "none" if not changed else "pending",
            "reason": "" if changed else "inventory_unchanged",
            "pr_number": None,
            "pr_url": None,
            "issue_number": None,
            "issue_url": None,
            "commit_sha": None,
            "error": None,
        },
    })
    return receipt


def write_receipt(path: pathlib.Path, receipt: Mapping[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
    path.write_text(rendered, encoding="utf-8")
    return sha256_bytes(rendered.encode("utf-8"))


def render_issue_body(receipt: Mapping[str, Any]) -> str:
    inventory = receipt.get("inventory") or {}
    validation = receipt.get("validation") or {}
    source = receipt.get("source") or {}
    publication = receipt.get("publication") or {}
    return (
        "## Health coverage inventory change request\n\n"
        "This bounded automation ticket tracks a changed health coverage inventory "
        "that needs independent Gira review before merge. It does not authorize a "
        "direct main push, auto-merge, or release publication.\n\n"
        f"- Workflow run: `{receipt.get('run_id')}` attempt `{receipt.get('run_attempt')}`\n"
        f"- Event/source: `{source.get('event')}` `{source.get('ref')}` @ `{source.get('sha')}`\n"
        f"- Observed at: `{receipt.get('observed_at')}`\n"
        f"- Branch: `{publication.get('branch')}`\n"
        f"- Inventory: `{inventory.get('path')}` (`{inventory.get('bytes')}` bytes, sha256 `{inventory.get('sha256')}`)\n"
        f"- Baseline sha256: `{inventory.get('baseline_sha256')}`\n"
        f"- Validation: `{validation.get('status')}`\n\n"
        "## Review handoff\n\n"
        "- Inspect the exact pull request head, observation receipt, and inventory diff artifact.\n"
        "- Record an independent review and merge only through the Gira finish flow after required checks.\n"
        "- The pull request is opened with the repository `GITHUB_TOKEN`; do not substitute a personal "
        "token or app credential to bypass workflow-trigger limitations.\n"
    )


def render_pr_body(receipt: Mapping[str, Any], *, issue_number: int, artifact_name: str) -> str:
    inventory = receipt.get("inventory") or {}
    change = receipt.get("change") or {}
    diff = change.get("diff") or {}
    validation = receipt.get("validation") or {}
    source = receipt.get("source") or {}
    publication = receipt.get("publication") or {}
    branch = str(publication.get("branch") or DEFAULT_BRANCH)
    commit_sha = str(publication.get("commit_sha") or "")
    marker = PR_MARKER_TEMPLATE.format(digest=inventory.get("sha256", ""))
    checks = validation.get("checks") or []
    check_lines = "\n".join(f"  - `{item}`" for item in checks) if checks else "  - (none recorded)"
    return (
        f"{marker}\n\n"
        "## Health coverage inventory refresh\n\n"
        "Automated observation changed `data/health-coverage-inventory.json`. "
        "This pull request is a reviewed change request only; it does not push main, "
        "request auto-merge, or publish release artifacts.\n\n"
        f"- Workflow run: `{receipt.get('run_id')}` attempt `{receipt.get('run_attempt')}`\n"
        f"- Event/source: `{source.get('event')}` `{source.get('ref')}` @ `{source.get('sha')}`\n"
        f"- Observed at: `{receipt.get('observed_at')}`\n"
        f"- Registry recorded at: `{receipt.get('registry_recorded_at')}`\n"
        f"- Branch: `{branch}`\n"
        f"- Candidate head: `{commit_sha}`\n"
        f"- Baseline sha256: `{inventory.get('baseline_sha256')}`\n"
        f"- Generated sha256: `{inventory.get('sha256')}` (`{inventory.get('bytes')}` bytes)\n"
        f"- Diff: `{diff.get('path')}` (sha256 `{diff.get('sha256')}`, `{diff.get('bytes')}` bytes)\n"
        f"- Validation: `{validation.get('status')}`\n"
        f"- Receipt artifact: `{artifact_name}` (retention 90 days)\n\n"
        "## Validation checks\n\n"
        f"{check_lines}\n\n"
        "## Review handoff (Gira / independent review)\n\n"
        f"- Gira ticket: Closes #{issue_number}\n"
        f"- Reviewer action: inspect the exact head, receipt, and diff; record an independent "
        f"review (independent receipt is mandatory), then merge only through "
        f"`gira ticket review {issue_number}` / the Gira finish flow "
        f"(`gira ticket finish {issue_number}`).\n"
        "- Do not merge directly, enable auto-merge, or push main. Preserve the generated inventory bytes.\n"
        f"- Suppressed-check operator command: `gh workflow run verify-release.yml --ref {branch} "
        f"-f expected_head_sha={commit_sha}`. This workflow does not dispatch it and does not need "
        "extra permissions or credentials.\n"
        "- Workflow token limitation: this PR was created with `GITHUB_TOKEN`. GitHub suppresses new "
        "`pull_request` / `push` workflow runs from that token, so hosted PR checks may need the "
        "manual dispatch above on this exact head. Do not add or substitute credentials to bypass "
        "the limitation.\n"
    )


def repository_name(value: Any) -> str | None:
    if isinstance(value, str) and "/" in value:
        return value
    if isinstance(value, Mapping):
        for key in ("full_name", "nameWithOwner"):
            candidate = value.get(key)
            if isinstance(candidate, str) and "/" in candidate:
                return candidate
        owner = value.get("owner")
        if isinstance(owner, Mapping):
            owner = owner.get("login")
        name = value.get("name")
        if isinstance(owner, str) and isinstance(name, str) and "/" not in name:
            return f"{owner}/{name}"
    return None


def list_open_prs(repo: str, branch: str) -> list[dict[str, Any]]:
    output = gh([
        "pr",
        "list",
        "--repo",
        repo,
        "--head",
        branch,
        "--state",
        "open",
        "--limit",
        "100",
        "--json",
        PR_JSON_FIELDS,
    ])
    try:
        payload = json.loads(output or "[]")
    except json.JSONDecodeError as exc:
        raise PublishError("gh pr list returned invalid JSON") from exc
    if not isinstance(payload, list):
        raise PublishError("gh pr list must return a JSON array")
    rows: list[dict[str, Any]] = []
    for row in payload:
        if not isinstance(row, dict):
            raise PublishError("gh pr list returned a non-object row")
        number = row.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise PublishError("gh pr list returned invalid number")
        rows.append(row)
    return rows


def pr_file_paths(pr: Mapping[str, Any]) -> list[str]:
    files = pr.get("files")
    if not isinstance(files, list):
        raise PublishError("pr_files_missing")
    paths: list[str] = []
    for item in files:
        if isinstance(item, Mapping):
            path = item.get("path")
        elif isinstance(item, str):
            path = item
        else:
            path = None
        if not isinstance(path, str) or not path:
            raise PublishError("pr_files_invalid")
        paths.append(path)
    return sorted(set(paths))


def verify_pr_exact(
    pr: Mapping[str, Any],
    *,
    repo: str,
    branch: str,
    expected_head_sha: str,
    inventory_rel: str,
) -> dict[str, Any]:
    if pr.get("headRefName") != branch:
        raise PublishError("pr_head_branch_mismatch")
    if pr.get("baseRefName") != "main":
        raise PublishError("pr_base_branch_mismatch")
    if pr.get("isCrossRepository") is not False:
        raise PublishError("pr_cross_repository_or_unknown")
    head_repo = repository_name(pr.get("headRepository"))
    if head_repo is None or head_repo.casefold() != repo.casefold():
        raise PublishError("pr_head_repository_mismatch")
    if pr.get("headRefOid") != expected_head_sha:
        raise PublishError("pr_head_sha_mismatch")
    if pr_file_paths(pr) != [inventory_rel]:
        raise PublishError("pr_changed_files_mismatch")
    number = pr.get("number")
    url = pr.get("url")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise PublishError("pr_number_invalid")
    if not isinstance(url, str) or url.rstrip("/") != f"https://github.com/{repo}/pull/{number}":
        raise PublishError("pr_url_mismatch")
    return dict(pr)


def extract_close_ref(body: str) -> int | None:
    matches = [int(match.group(1)) for match in CLOSE_REF_RE.finditer(body or "")]
    if not matches:
        return None
    if len(matches) != 1:
        raise PublishError("ambiguous_tracking_issue_reference")
    return matches[0]


def verify_tracking_issue(repo: str, issue_number: int) -> dict[str, Any]:
    if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number < 1:
        raise PublishError("tracking_issue_number_invalid")
    output = gh([
        "issue",
        "view",
        str(issue_number),
        "--repo",
        repo,
        "--json",
        ISSUE_JSON_FIELDS,
    ])
    try:
        issue = json.loads(output or "{}")
    except json.JSONDecodeError as exc:
        raise PublishError("gh issue view returned invalid JSON") from exc
    if not isinstance(issue, dict):
        raise PublishError("gh issue view must return a JSON object")
    if issue.get("number") != issue_number:
        raise PublishError("tracking_issue_number_mismatch")
    if issue.get("title") != ISSUE_TITLE:
        raise PublishError("tracking_issue_title_mismatch")
    if str(issue.get("state") or "").lower() != "open":
        raise PublishError("tracking_issue_not_open")
    expected_url = f"https://github.com/{repo}/issues/{issue_number}"
    if str(issue.get("url") or "").rstrip("/") != expected_url:
        raise PublishError("tracking_issue_repository_mismatch")
    return issue


def ensure_tracking_issue(repo: str, receipt: Mapping[str, Any]) -> dict[str, Any]:
    output = gh([
        "issue",
        "list",
        "--repo",
        repo,
        "--state",
        "open",
        "--limit",
        "200",
        "--json",
        "number,title,url,state",
    ])
    try:
        payload = json.loads(output or "[]")
    except json.JSONDecodeError as exc:
        raise PublishError("gh issue list returned invalid JSON") from exc
    if not isinstance(payload, list):
        raise PublishError("gh issue list must return a JSON array")
    matches = [
        row for row in payload
        if isinstance(row, dict)
        and row.get("title") == ISSUE_TITLE
        and str(row.get("state") or "open").lower() == "open"
    ]
    if len(matches) > 1:
        raise PublishError("multiple_open_tracking_issues")
    if matches:
        number = matches[0].get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise PublishError("gh issue list returned invalid issue number")
        issue = verify_tracking_issue(repo, number)
        return {"number": number, "url": str(issue["url"]), "action": "reused"}
    body = render_issue_body(receipt)
    url = gh([
        "issue",
        "create",
        "--repo",
        repo,
        "--title",
        ISSUE_TITLE,
        "--body-file",
        "-",
    ], input_text=body)
    number = parse_url_number(url, "issues")
    expected_url = f"https://github.com/{repo}/issues/{number}"
    if url.strip().rstrip("/") != expected_url:
        raise PublishError("created_issue_url_mismatch")
    issue = verify_tracking_issue(repo, number)
    return {"number": number, "url": str(issue["url"]), "action": "created"}


def fetch_remote_branch(root: pathlib.Path, branch: str) -> str | None:
    ensure_safe_branch(branch)
    output = run_git(root, ["ls-remote", "--heads", "origin", f"refs/heads/{branch}"]).strip()
    if not output:
        return None
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) != 1:
        raise PublishError("remote_branch_lookup_ambiguous")
    sha = lines[0].split()[0]
    if not SHA40_RE.fullmatch(sha):
        raise PublishError("remote_branch_sha_invalid")
    run_git(root, ["fetch", "--no-tags", "origin", f"refs/heads/{branch}"])
    fetched = run_git(root, ["rev-parse", "FETCH_HEAD"]).strip()
    if fetched != sha:
        raise PublishError("remote_branch_head_changed_during_fetch")
    return sha


def verify_branch_changes(
    root: pathlib.Path,
    main_sha: str,
    branch_sha: str,
    inventory_rel: str,
) -> None:
    if not SHA40_RE.fullmatch(branch_sha):
        raise PublishError("remote_branch_sha_invalid")
    try:
        merge_base = run_git(root, ["merge-base", main_sha, branch_sha]).strip()
    except PublishError as exc:
        raise PublishError("remote_branch_has_no_common_base") from exc
    if not SHA40_RE.fullmatch(merge_base):
        raise PublishError("remote_branch_merge_base_invalid")
    changed = sorted(
        line.strip()
        for line in run_git(root, ["diff", "--name-only", merge_base, branch_sha]).splitlines()
        if line.strip()
    )
    if changed != [inventory_rel]:
        raise PublishError("remote_branch_changed_files_mismatch")


def git_blob_at(root: pathlib.Path, commit_sha: str, inventory_rel: str) -> bytes:
    return run_git_bytes(root, ["show", f"{commit_sha}:{inventory_rel}"])


def build_candidate_commit(
    *,
    root: pathlib.Path,
    parent_sha: str,
    inventory_rel: str,
    generated_bytes: bytes,
    observed_at: str,
) -> str:
    if not SHA40_RE.fullmatch(parent_sha):
        raise PublishError("candidate_parent_sha_invalid")
    worktree = pathlib.Path(tempfile.mkdtemp(prefix="health-coverage-inventory-candidate-"))
    shutil.rmtree(worktree)
    try:
        run_git(root, ["worktree", "add", "--detach", str(worktree), parent_sha])
        target = worktree / inventory_rel
        if target.is_symlink() or not target.is_file():
            raise PublishError("candidate_inventory_path_missing")
        target.write_bytes(generated_bytes)
        run_git(worktree, ["add", "--", inventory_rel])
        staged = sorted(
            line.strip()
            for line in run_git(worktree, ["diff", "--cached", "--name-only"]).splitlines()
            if line.strip()
        )
        if staged != [inventory_rel]:
            raise PublishError("candidate_staged_paths_mismatch")
        unstaged = sorted(
            line.strip()
            for line in run_git(worktree, ["diff", "--name-only"]).splitlines()
            if line.strip()
        )
        if unstaged:
            raise PublishError("candidate_unstaged_paths_present")
        identity_env = {
            "GIT_AUTHOR_NAME": "github-actions[bot]",
            "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
            "GIT_COMMITTER_NAME": "github-actions[bot]",
            "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
            "GIT_AUTHOR_DATE": observed_at,
            "GIT_COMMITTER_DATE": observed_at,
        }
        run_git(worktree, ["commit", "-m", "chore(inventory): refresh health coverage inventory"], env=identity_env)
        commit_sha = run_git(worktree, ["rev-parse", "HEAD"]).strip()
        if not SHA40_RE.fullmatch(commit_sha):
            raise PublishError("candidate_commit_sha_invalid")
        committed_paths = sorted(
            line.strip()
            for line in run_git(worktree, ["diff", "--name-only", parent_sha, commit_sha]).splitlines()
            if line.strip()
        )
        if committed_paths != [inventory_rel]:
            raise PublishError("candidate_committed_paths_mismatch")
        if git_blob_at(root, commit_sha, inventory_rel) != generated_bytes:
            raise PublishError("candidate_inventory_bytes_mismatch")
        return commit_sha
    finally:
        try:
            run_git(root, ["worktree", "remove", str(worktree)])
        except PublishError:
            shutil.rmtree(worktree, ignore_errors=True)
            try:
                run_git(root, ["worktree", "prune"])
            except PublishError:
                pass


def push_fast_forward(root: pathlib.Path, branch: str, commit_sha: str) -> None:
    ensure_safe_branch(branch)
    if not SHA40_RE.fullmatch(commit_sha):
        raise PublishError("candidate_commit_sha_invalid")
    run_git(root, ["push", "origin", f"{commit_sha}:refs/heads/{branch}"])
    remote = run_git(root, ["ls-remote", "--heads", "origin", f"refs/heads/{branch}"]).strip()
    if not remote:
        raise PublishError("remote_branch_missing_after_push")
    remote_sha = remote.splitlines()[0].split()[0]
    if remote_sha != commit_sha:
        raise PublishError("remote_branch_push_readback_mismatch")


def verify_remote_candidate(
    *,
    root: pathlib.Path,
    main_sha: str,
    branch: str,
    commit_sha: str,
    inventory_rel: str,
    generated_bytes: bytes,
) -> None:
    verify_branch_changes(root, main_sha, commit_sha, inventory_rel)
    if git_blob_at(root, commit_sha, inventory_rel) != generated_bytes:
        raise PublishError("remote_head_inventory_mismatch")
    remote = run_git(root, ["ls-remote", "--heads", "origin", f"refs/heads/{branch}"]).strip()
    if not remote or remote.splitlines()[0].split()[0] != commit_sha:
        raise PublishError("remote_branch_head_readback_mismatch")


def publish_change_request(
    *,
    root: pathlib.Path,
    repo: str,
    receipt: dict[str, Any],
    receipt_path: pathlib.Path,
    inventory_path: pathlib.Path,
    inventory_rel: str,
    branch: str,
    observed_at: str,
    artifact_name: str,
) -> None:
    publication = receipt["publication"]
    publication["repository"] = repo
    main_sha = run_git(root, ["rev-parse", "HEAD"]).strip()
    if not SHA40_RE.fullmatch(main_sha):
        raise PublishError("base_head_invalid")
    source_sha = str(receipt.get("source", {}).get("sha") or "")
    if source_sha and source_sha != main_sha:
        raise PublishError("base_head_mismatch")
    source_ref = str(receipt.get("source", {}).get("ref") or "")
    if source_ref != "refs/heads/main":
        raise PublishError("base_ref_not_main")
    generated_bytes = inventory_path.read_bytes()

    existing_prs = list_open_prs(repo, branch)
    if len(existing_prs) > 1:
        raise PublishError("multiple_open_reviewable_prs")
    existing_pr = existing_prs[0] if existing_prs else None
    remote_sha = fetch_remote_branch(root, branch)

    if existing_pr is not None:
        if remote_sha is None:
            raise PublishError("open_pr_branch_missing")
        verify_branch_changes(root, main_sha, remote_sha, inventory_rel)
        pr = verify_pr_exact(
            existing_pr,
            repo=repo,
            branch=branch,
            expected_head_sha=remote_sha,
            inventory_rel=inventory_rel,
        )
        issue_number = extract_close_ref(str(pr.get("body") or ""))
        if issue_number is None:
            raise PublishError("tracking_issue_reference_missing")
        issue = verify_tracking_issue(repo, issue_number)
        publication["issue_number"] = issue_number
        publication["issue_url"] = str(issue["url"])
        remote_inventory = git_blob_at(root, remote_sha, inventory_rel)
        marker = PR_MARKER_TEMPLATE.format(digest=receipt["inventory"]["sha256"])
        body_has_marker = marker in str(pr.get("body") or "")
        if remote_inventory == generated_bytes:
            commit_sha = remote_sha
            if body_has_marker:
                publication.update({
                    "action": "reused_pr",
                    "reason": "verified exact PR, remote head bytes, and tracking issue already present",
                    "pr_number": int(pr["number"]),
                    "pr_url": str(pr["url"]),
                    "commit_sha": commit_sha,
                })
                write_receipt(receipt_path, receipt)
                return
            action = "reused_pr_updated"
            reason = "recovered stale reviewable PR body for the verified remote candidate"
        else:
            commit_sha = build_candidate_commit(
                root=root,
                parent_sha=remote_sha,
                inventory_rel=inventory_rel,
                generated_bytes=generated_bytes,
                observed_at=observed_at,
            )
            push_fast_forward(root, branch, commit_sha)
            verify_remote_candidate(
                root=root,
                main_sha=main_sha,
                branch=branch,
                commit_sha=commit_sha,
                inventory_rel=inventory_rel,
                generated_bytes=generated_bytes,
            )
            after_prs = list_open_prs(repo, branch)
            if len(after_prs) != 1:
                raise PublishError("open_pr_readback_ambiguous_after_push")
            pr = verify_pr_exact(
                after_prs[0],
                repo=repo,
                branch=branch,
                expected_head_sha=commit_sha,
                inventory_rel=inventory_rel,
            )
            action = "reused_pr_updated"
            reason = "fast-forwarded the verified open reviewable PR candidate"

        publication["commit_sha"] = commit_sha
        body = render_pr_body(receipt, issue_number=issue_number, artifact_name=artifact_name)
        gh([
            "pr",
            "edit",
            str(pr["number"]),
            "--repo",
            repo,
            "--body-file",
            "-",
        ], input_text=body)
        readback_prs = list_open_prs(repo, branch)
        if len(readback_prs) != 1:
            raise PublishError("pr_readback_ambiguous_after_body_update")
        verified = verify_pr_exact(
            readback_prs[0],
            repo=repo,
            branch=branch,
            expected_head_sha=commit_sha,
            inventory_rel=inventory_rel,
        )
        if extract_close_ref(str(verified.get("body") or "")) != issue_number:
            raise PublishError("pr_tracking_issue_reference_mismatch")
        publication.update({
            "action": action,
            "reason": reason,
            "pr_number": int(verified["number"]),
            "pr_url": str(verified["url"]),
            "commit_sha": commit_sha,
        })
        write_receipt(receipt_path, receipt)
        return

    if remote_sha is not None:
        verify_branch_changes(root, main_sha, remote_sha, inventory_rel)
        remote_inventory = git_blob_at(root, remote_sha, inventory_rel)
        if remote_inventory == generated_bytes:
            commit_sha = remote_sha
        else:
            commit_sha = build_candidate_commit(
                root=root,
                parent_sha=remote_sha,
                inventory_rel=inventory_rel,
                generated_bytes=generated_bytes,
                observed_at=observed_at,
            )
            push_fast_forward(root, branch, commit_sha)
    else:
        commit_sha = build_candidate_commit(
            root=root,
            parent_sha=main_sha,
            inventory_rel=inventory_rel,
            generated_bytes=generated_bytes,
            observed_at=observed_at,
        )
        push_fast_forward(root, branch, commit_sha)
    verify_remote_candidate(
        root=root,
        main_sha=main_sha,
        branch=branch,
        commit_sha=commit_sha,
        inventory_rel=inventory_rel,
        generated_bytes=generated_bytes,
    )
    issue = ensure_tracking_issue(repo, receipt)
    issue_number = int(issue["number"])
    issue_url = str(issue["url"])
    publication["issue_number"] = issue_number
    publication["issue_url"] = issue_url
    publication["commit_sha"] = commit_sha
    body = render_pr_body(receipt, issue_number=issue_number, artifact_name=artifact_name)
    url = gh([
        "pr",
        "create",
        "--repo",
        repo,
        "--base",
        "main",
        "--head",
        branch,
        "--title",
        PR_TITLE,
        "--body-file",
        "-",
    ], input_text=body)
    pr_number = parse_url_number(url, "pull")
    after = list_open_prs(repo, branch)
    if len(after) != 1:
        raise PublishError("created_pr_readback_ambiguous")
    verified = verify_pr_exact(
        after[0],
        repo=repo,
        branch=branch,
        expected_head_sha=commit_sha,
        inventory_rel=inventory_rel,
    )
    if int(verified["number"]) != pr_number:
        raise PublishError("created_pr_number_mismatch")
    if extract_close_ref(str(verified.get("body") or "")) != issue_number:
        raise PublishError("created_pr_tracking_issue_reference_mismatch")
    publication.update({
        "action": "created_pr",
        "reason": "inventory changed and a reviewable change request was opened",
        "pr_number": pr_number,
        "pr_url": url.strip(),
        "commit_sha": commit_sha,
    })
    write_receipt(receipt_path, receipt)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=pathlib.Path, default=pathlib.Path("."))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--inventory", type=pathlib.Path, default=pathlib.Path("data/health-coverage-inventory.json"))
    parser.add_argument("--baseline", type=pathlib.Path, required=True)
    parser.add_argument("--receipt", type=pathlib.Path, default=DEFAULT_RECEIPT)
    parser.add_argument("--diff", type=pathlib.Path, default=DEFAULT_DIFF)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-attempt", default="1")
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--source-ref", default=os.environ.get("GITHUB_REF", ""))
    parser.add_argument("--source-sha", default=os.environ.get("GITHUB_SHA", ""))
    parser.add_argument("--observed-at", default=None)
    parser.add_argument("--registry-recorded-at", default="")
    parser.add_argument("--validation-status", default="passed")
    parser.add_argument("--validation-exit-code", type=int, default=0)
    parser.add_argument("--validation-check", action="append", default=[])
    parser.add_argument("--validation-result", action="append", default=[])
    parser.add_argument("--branch", default=DEFAULT_BRANCH)
    parser.add_argument("--artifact-name", default="")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo):
        parser.error("--repo must be an OWNER/REPO identifier")
    if not re.fullmatch(r"[0-9]+", str(args.run_id)):
        parser.error("--run-id must be a decimal identifier")
    if not re.fullmatch(r"[0-9]+", str(args.run_attempt)):
        parser.error("--run-attempt must be a decimal identifier")
    if args.validation_status not in {"passed", "failed"}:
        parser.error("--validation-status must be passed or failed")
    if args.validation_exit_code < 0:
        parser.error("--validation-exit-code must be non-negative")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    root = args.root.resolve()
    inventory_path = resolve_path(root, args.inventory)
    baseline_path = resolve_path(root, args.baseline)
    receipt_path = resolve_path(root, args.receipt)
    diff_path = resolve_path(root, args.diff)
    observed_at = args.observed_at or utc_now()
    artifact_name = args.artifact_name or f"health-coverage-inventory-{args.run_id}"
    try:
        inventory_rel = inventory_path.relative_to(root).as_posix()
    except ValueError:
        print("FAIL publish health coverage inventory: inventory outside repository root", file=sys.stderr)
        return 1

    validation_status = args.validation_status
    if validation_status != "passed" or args.validation_exit_code != 0:
        receipt = build_failure_receipt(
            root=root,
            inventory_path=inventory_path,
            baseline_path=baseline_path,
            args=args,
            observed_at=observed_at,
            reason=f"validation_failed (exit {args.validation_exit_code})",
            change_status="validation_failed",
        )
        write_receipt(receipt_path, receipt)
        print(f"FAIL publish health coverage inventory: {receipt['publication']['error']}", file=sys.stderr)
        return 1
    if not args.validation_check:
        receipt = build_failure_receipt(
            root=root,
            inventory_path=inventory_path,
            baseline_path=baseline_path,
            args=args,
            observed_at=observed_at,
            reason="missing_validation_evidence",
        )
        write_receipt(receipt_path, receipt)
        print(f"FAIL publish health coverage inventory: {receipt['publication']['error']}", file=sys.stderr)
        return 1
    if not baseline_path.is_file():
        receipt = build_failure_receipt(
            root=root,
            inventory_path=inventory_path,
            baseline_path=baseline_path,
            args=args,
            observed_at=observed_at,
            reason="missing_baseline_inventory",
        )
        write_receipt(receipt_path, receipt)
        print(f"FAIL publish health coverage inventory: {receipt['publication']['error']}", file=sys.stderr)
        return 1
    if not inventory_path.is_file():
        receipt = build_failure_receipt(
            root=root,
            inventory_path=inventory_path,
            baseline_path=baseline_path,
            args=args,
            observed_at=observed_at,
            reason="missing_generated_inventory",
        )
        write_receipt(receipt_path, receipt)
        print(f"FAIL publish health coverage inventory: {receipt['publication']['error']}", file=sys.stderr)
        return 1

    try:
        receipt = build_receipt(
            root=root,
            inventory_path=inventory_path,
            baseline_path=baseline_path,
            diff_path=diff_path,
            args=args,
            observed_at=observed_at,
        )
    except Exception as exc:  # noqa: BLE001 - preserve a sanitized failure receipt
        safe = sanitize_error(exc)
        receipt = build_failure_receipt(
            root=root,
            inventory_path=inventory_path,
            baseline_path=baseline_path,
            args=args,
            observed_at=observed_at,
            reason=f"inventory_evidence_invalid: {safe}",
        )
        write_receipt(receipt_path, receipt)
        print(f"FAIL publish health coverage inventory: {receipt['publication']['error']}", file=sys.stderr)
        return 1

    if not receipt["change"]["changed"]:
        receipt["publication"].update({"action": "none", "reason": "inventory_unchanged"})
        write_receipt(receipt_path, receipt)
        print(json.dumps({
            "status": "no_change",
            "receipt": str(receipt_path),
            "inventory_sha256": receipt["inventory"]["sha256"],
            "validation": receipt["validation"]["status"],
        }, ensure_ascii=False))
        return 0

    write_receipt(receipt_path, receipt)
    try:
        publish_change_request(
            root=root,
            repo=args.repo,
            receipt=receipt,
            receipt_path=receipt_path,
            inventory_path=inventory_path,
            inventory_rel=inventory_rel,
            branch=args.branch,
            observed_at=observed_at,
            artifact_name=artifact_name,
        )
    except Exception as exc:  # noqa: BLE001 - preserve failure in receipt and exit nonzero
        message = sanitize_error(exc)
        receipt["publication"].update({"action": "failed", "error": message, "reason": message})
        try:
            write_receipt(receipt_path, receipt)
        except OSError:
            pass
        print(f"FAIL publish health coverage inventory: {message}", file=sys.stderr)
        return 1

    print(json.dumps({
        "status": "changed",
        "action": receipt["publication"]["action"],
        "receipt": str(receipt_path),
        "inventory_sha256": receipt["inventory"]["sha256"],
        "branch": receipt["publication"]["branch"],
        "commit_sha": receipt["publication"]["commit_sha"],
        "issue_number": receipt["publication"]["issue_number"],
        "issue_url": receipt["publication"]["issue_url"],
        "pr_number": receipt["publication"]["pr_number"],
        "pr_url": receipt["publication"]["pr_url"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
