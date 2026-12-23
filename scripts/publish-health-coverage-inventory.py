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
PR_MARKER_RE = re.compile(r"<!-- datapan-health-coverage-inventory:v1 sha256=([0-9a-f]{64}) -->")
ISSUE_MARKER = "<!-- datapan-health-coverage-inventory-issue:v1 -->"
# Real gh CLI author JSON has the shape {"is_bot": true, "login": "app/github-actions"}.
AUTOMATION_AUTHOR_LOGINS = frozenset({"github-actions", "app/github-actions", "github-actions[bot]"})
AUTOMATION_QUALIFIED_AUTHOR_LOGINS = frozenset({"app/github-actions", "github-actions[bot]"})
OPEN_PR_SCAN_LIMIT = 100
CLOSE_REF_RE = re.compile(r"\b(?:Closes|Fixes|Resolves)\s+#([1-9][0-9]*)\b", re.IGNORECASE)
SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
AUTOMATION_BRANCH_SUFFIX_RE = re.compile(r"^[0-9a-f]{12}-[0-9a-f]{12}$")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
DEFAULT_RECEIPT = pathlib.Path("observation-receipt.json")
DEFAULT_DIFF = pathlib.Path("inventory.diff")
PR_JSON_FIELDS = (
    "number,url,headRefOid,headRefName,baseRefName,isCrossRepository,"
    "headRepository,author,body,title,files"
)
ISSUE_JSON_FIELDS = "number,title,state,url,author,body"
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
            "superseded_pr_number": None,
            "superseded_pr_url": None,
            "review_invalidated": False,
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
            "superseded_pr_number": None,
            "superseded_pr_url": None,
            "review_invalidated": False,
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
        f"{ISSUE_MARKER}\n\n"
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
        "- Run `scripts/local-reviewer.py verify-merge --repo StatPan/datapan-registry --pr <PR number> "
        "--head-sha <exact head> --evidence <independent-review-evidence.json>` before merge. Native GitHub "
        "approval alone is not sufficient; an independent review receipt is mandatory.\n"
        "- Preview the Gira finish with `gira ticket finish <issue> --repo "
        "StatPan/datapan-registry --dry-run`, then apply only after verifying the pinned evidence and "
        "exact head with `gira ticket finish <issue> --repo "
        "StatPan/datapan-registry --apply`.\n"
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
        f"review receipt (mandatory).\n"
        f"- Required merge gate: `scripts/local-reviewer.py verify-merge --repo StatPan/datapan-registry "
        f"--pr <PR number> --head-sha {commit_sha} --evidence <independent-review-evidence.json>` must "
        "verify this exact head and evidence. Native GitHub approval alone is not sufficient.\n"
        f"- Pinned Gira review: `gira ticket review {issue_number} --repo StatPan/datapan-registry "
        f"--pr <PR number> --diff-summary`.\n"
        f"- Pinned Gira finish: preview `gira ticket finish {issue_number} --repo "
        f"StatPan/datapan-registry --dry-run`, then run `gira ticket finish {issue_number} --repo "
        f"StatPan/datapan-registry --apply` only after verifying the exact head and evidence.\n"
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


def candidate_branch(branch_prefix: str, main_sha: str, inventory_digest: str) -> str:
    ensure_safe_branch(branch_prefix)
    if not SHA40_RE.fullmatch(main_sha):
        raise PublishError("candidate_branch_main_sha_invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", inventory_digest):
        raise PublishError("candidate_branch_inventory_digest_invalid")
    return f"{branch_prefix}-{main_sha[:12]}-{inventory_digest[:12]}"


def is_automation_branch(branch_prefix: str, branch: Any) -> bool:
    if not isinstance(branch, str) or not branch:
        return False
    if branch == branch_prefix:
        return True
    prefix = f"{branch_prefix}-"
    if not branch.startswith(prefix):
        return False
    return bool(AUTOMATION_BRANCH_SUFFIX_RE.fullmatch(branch[len(prefix):]))


def author_login(value: Any) -> str | None:
    if isinstance(value, Mapping):
        login = value.get("login")
        is_bot = value.get("is_bot")
    elif isinstance(value, str):
        login = value
        is_bot = None
    else:
        return None
    if not isinstance(login, str) or login not in AUTOMATION_AUTHOR_LOGINS:
        return None
    if is_bot is False:
        return None
    if login in AUTOMATION_QUALIFIED_AUTHOR_LOGINS:
        return login
    if is_bot is True:
        return login
    return None


def verify_automation_author(value: Any, *, error: str) -> None:
    if author_login(value) is None:
        raise PublishError(error)


def list_open_prs(repo: str, branch: str | None = None) -> list[dict[str, Any]]:
    args = ["pr", "list", "--repo", repo]
    if branch is not None:
        args.extend(["--head", branch])
    args.extend([
        "--state",
        "open",
        "--limit",
        str(OPEN_PR_SCAN_LIMIT),
        "--json",
        PR_JSON_FIELDS,
    ])
    output = gh(args)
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
    if branch is None and len(rows) >= OPEN_PR_SCAN_LIMIT:
        raise PublishError("open_pr_scan_full_page")
    return rows


def open_automation_prs(repo: str, branch_prefix: str) -> list[dict[str, Any]]:
    rows = list_open_prs(repo)
    return [
        row for row in rows
        if is_automation_branch(branch_prefix, row.get("headRefName"))
    ]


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
    verify_automation_author(pr.get("author"), error="pr_author_mismatch")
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
    verify_automation_author(issue.get("author"), error="tracking_issue_author_mismatch")
    if str(issue.get("body") or "").count(ISSUE_MARKER) != 1:
        raise PublishError("tracking_issue_marker_missing_or_ambiguous")
    if str(issue.get("state") or "").lower() != "open":
        raise PublishError("tracking_issue_not_open")
    expected_url = f"https://github.com/{repo}/issues/{issue_number}"
    if str(issue.get("url") or "").rstrip("/") != expected_url:
        raise PublishError("tracking_issue_repository_mismatch")
    return issue


def is_ancestor(root: pathlib.Path, ancestor_sha: str, descendant_sha: str) -> bool:
    if not SHA40_RE.fullmatch(ancestor_sha) or not SHA40_RE.fullmatch(descendant_sha):
        raise PublishError("ancestry_identity_invalid")
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor_sha, descendant_sha],
        cwd=root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise PublishError("git_ancestry_check_failed")


def verify_remote_main(root: pathlib.Path, expected_sha: str) -> None:
    if not SHA40_RE.fullmatch(expected_sha):
        raise PublishError("source_sha_invalid")
    output = run_git(root, ["ls-remote", "--heads", "origin", "refs/heads/main"]).strip()
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) != 1:
        raise PublishError("remote_main_lookup_ambiguous")
    actual_sha = lines[0].split()[0]
    if not SHA40_RE.fullmatch(actual_sha) or actual_sha != expected_sha:
        raise PublishError("current_main_mismatch")


def verify_commit_identity(root: pathlib.Path, commit_sha: str) -> None:
    if not SHA40_RE.fullmatch(commit_sha):
        raise PublishError("commit_identity_invalid")
    output = run_git(root, ["show", "-s", "--format=%an%n%ae%n%cn%n%ce", commit_sha])
    bot_identity = [
        "github-actions[bot]",
        "41898282+github-actions[bot]@users.noreply.github.com",
    ]
    if output.splitlines() != bot_identity + bot_identity:
        raise PublishError("automation_pr_commit_identity_mismatch")


def pr_ownership_marker_digest(body: str) -> str:
    matches = PR_MARKER_RE.findall(body or "")
    if len(matches) != 1:
        raise PublishError("pr_ownership_marker_missing_or_ambiguous")
    return matches[0]


def verify_automation_pr_ownership(
    *,
    root: pathlib.Path,
    repo: str,
    pr: Mapping[str, Any],
    main_sha: str,
    branch_prefix: str,
    inventory_rel: str,
) -> dict[str, Any]:
    branch = str(pr.get("headRefName") or "")
    if not is_automation_branch(branch_prefix, branch):
        raise PublishError("automation_pr_branch_not_owned")
    if pr.get("title") != PR_TITLE:
        raise PublishError("automation_pr_title_mismatch")
    remote_sha = fetch_remote_branch(root, branch)
    if remote_sha is None:
        raise PublishError("automation_pr_branch_missing")
    verify_branch_changes(root, main_sha, remote_sha, inventory_rel)
    verified_pr = verify_pr_exact(
        pr,
        repo=repo,
        branch=branch,
        expected_head_sha=remote_sha,
        inventory_rel=inventory_rel,
    )
    verify_commit_identity(root, remote_sha)
    remote_bytes = git_blob_at(root, remote_sha, inventory_rel)
    marker_digest = pr_ownership_marker_digest(str(verified_pr.get("body") or ""))
    if marker_digest != sha256_bytes(remote_bytes):
        raise PublishError("automation_pr_marker_bytes_mismatch")
    issue_number = extract_close_ref(str(verified_pr.get("body") or ""))
    if issue_number is None:
        raise PublishError("tracking_issue_reference_missing")
    issue = verify_tracking_issue(repo, issue_number)
    return {
        "pr": verified_pr,
        "branch": branch,
        "remote_sha": remote_sha,
        "remote_bytes": remote_bytes,
        "issue_number": issue_number,
        "issue": issue,
    }


def close_superseded_pr(repo: str, pr_number: int, reason: str) -> None:
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number < 1:
        raise PublishError("supersede_pr_number_invalid")
    safe_reason = sanitize_error(reason)
    comment = (
        "Superseded by health coverage inventory refresh: review invalidated "
        f"({safe_reason}). Do not merge this stale candidate; use the latest "
        "observation receipt and replacement change request."
    )
    gh([
        "pr",
        "close",
        str(pr_number),
        "--repo",
        repo,
        "--comment",
        comment,
    ])


def supersede_stale_for_no_change(
    *,
    root: pathlib.Path,
    repo: str,
    receipt: dict[str, Any],
    receipt_path: pathlib.Path,
    branch_prefix: str,
    inventory_rel: str,
) -> None:
    publication = receipt["publication"]
    publication["repository"] = repo
    ensure_safe_branch(branch_prefix)
    source_sha = str(receipt.get("source", {}).get("sha") or "")
    if not SHA40_RE.fullmatch(source_sha):
        raise PublishError("base_head_mismatch")
    main_sha = run_git(root, ["rev-parse", "HEAD"]).strip()
    if main_sha != source_sha:
        raise PublishError("base_head_mismatch")
    if str(receipt.get("source", {}).get("ref") or "") != "refs/heads/main":
        raise PublishError("base_ref_not_main")
    verify_remote_main(root, source_sha)
    candidates = open_automation_prs(repo, branch_prefix)
    if len(candidates) > 1:
        raise PublishError("ambiguous_multiple_open_automation_prs")
    if not candidates:
        publication.update({"action": "none", "reason": "inventory_unchanged"})
        write_receipt(receipt_path, receipt)
        return
    ownership = verify_automation_pr_ownership(
        root=root,
        repo=repo,
        pr=candidates[0],
        main_sha=main_sha,
        branch_prefix=branch_prefix,
        inventory_rel=inventory_rel,
    )
    reason = "inventory observation is no-change; stale automation candidate review invalidated"
    verify_remote_main(root, source_sha)
    close_superseded_pr(repo, int(ownership["pr"]["number"]), reason)
    publication.update({
        "action": "superseded_pr",
        "reason": reason,
        "branch": ownership["branch"],
        "issue_number": ownership["issue_number"],
        "issue_url": str(ownership["issue"]["url"]),
        "superseded_pr_number": int(ownership["pr"]["number"]),
        "superseded_pr_url": str(ownership["pr"]["url"]),
        "pr_number": int(ownership["pr"]["number"]),
        "pr_url": str(ownership["pr"]["url"]),
        "review_invalidated": True,
    })
    remaining = open_automation_prs(repo, branch_prefix)
    if remaining:
        raise PublishError("open_automation_pr_race_after_close")
    verify_remote_main(root, source_sha)
    write_receipt(receipt_path, receipt)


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
    source_sha: str,
    branch: str,
    commit_sha: str,
    inventory_rel: str,
    generated_bytes: bytes,
) -> None:
    if not is_ancestor(root, source_sha, commit_sha):
        raise PublishError("candidate_missing_observed_source")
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
    branch_prefix = ensure_safe_branch(branch)
    main_sha = run_git(root, ["rev-parse", "HEAD"]).strip()
    if not SHA40_RE.fullmatch(main_sha):
        raise PublishError("base_head_invalid")
    source_sha = str(receipt.get("source", {}).get("sha") or "")
    if not SHA40_RE.fullmatch(source_sha) or source_sha != main_sha:
        raise PublishError("base_head_mismatch")
    source_ref = str(receipt.get("source", {}).get("ref") or "")
    if source_ref != "refs/heads/main":
        raise PublishError("base_ref_not_main")
    verify_remote_main(root, source_sha)
    generated_bytes = inventory_path.read_bytes()
    inventory_digest = str(receipt["inventory"]["sha256"])
    candidate = candidate_branch(branch_prefix, main_sha, inventory_digest)
    publication["branch"] = candidate

    candidates = open_automation_prs(repo, branch_prefix)
    if len(candidates) > 1:
        raise PublishError("ambiguous_multiple_open_automation_prs")
    if len(candidates) == 1:
        ownership = verify_automation_pr_ownership(
            root=root,
            repo=repo,
            pr=candidates[0],
            main_sha=main_sha,
            branch_prefix=branch_prefix,
            inventory_rel=inventory_rel,
        )
        old_pr = ownership["pr"]
        old_branch = ownership["branch"]
        old_sha = ownership["remote_sha"]
        old_bytes = ownership["remote_bytes"]
        includes_current_main = is_ancestor(root, main_sha, old_sha)
        if old_branch == candidate and includes_current_main and old_bytes == generated_bytes:
            publication.update({
                "action": "reused_pr",
                "reason": "verified exact candidate branch, remote bytes, marker, and tracking issue already present",
                "branch": candidate,
                "pr_number": int(old_pr["number"]),
                "pr_url": str(old_pr["url"]),
                "issue_number": ownership["issue_number"],
                "issue_url": str(ownership["issue"]["url"]),
                "commit_sha": old_sha,
            })
            write_receipt(receipt_path, receipt)
            return
        if not includes_current_main:
            stale_reason = (
                "source revision changed; candidate branch does not include current main "
                f"{main_sha}"
            )
        elif old_bytes != generated_bytes:
            stale_reason = "inventory observation changed; candidate bytes differ from latest observed inventory"
        else:
            stale_reason = "candidate branch is not the current verified candidate"
        verify_remote_main(root, source_sha)
        close_superseded_pr(repo, int(old_pr["number"]), stale_reason)
        publication.update({
            "superseded_pr_number": int(old_pr["number"]),
            "superseded_pr_url": str(old_pr["url"]),
            "superseded_reason": sanitize_error(stale_reason),
            "review_invalidated": True,
        })
        remaining = open_automation_prs(repo, branch_prefix)
        if remaining:
            raise PublishError("open_automation_pr_race_after_close")
        verify_remote_main(root, source_sha)

    remote_candidate = fetch_remote_branch(root, candidate)
    if remote_candidate is not None:
        verify_branch_changes(root, main_sha, remote_candidate, inventory_rel)
        if not is_ancestor(root, source_sha, remote_candidate):
            raise PublishError("candidate_missing_observed_source")
        if git_blob_at(root, remote_candidate, inventory_rel) != generated_bytes:
            raise PublishError("candidate_branch_inventory_mismatch")
        verify_commit_identity(root, remote_candidate)
        commit_sha = remote_candidate
    else:
        commit_sha = build_candidate_commit(
            root=root,
            parent_sha=main_sha,
            inventory_rel=inventory_rel,
            generated_bytes=generated_bytes,
            observed_at=observed_at,
        )
        if not is_ancestor(root, source_sha, commit_sha):
            raise PublishError("candidate_missing_observed_source")
        push_fast_forward(root, candidate, commit_sha)

    verify_remote_candidate(
        root=root,
        main_sha=main_sha,
        source_sha=source_sha,
        branch=candidate,
        commit_sha=commit_sha,
        inventory_rel=inventory_rel,
        generated_bytes=generated_bytes,
    )
    verify_remote_main(root, source_sha)
    issue = ensure_tracking_issue(repo, receipt)
    issue_number = int(issue["number"])
    issue_url = str(issue["url"])
    verify_remote_main(root, source_sha)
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
        candidate,
        "--title",
        PR_TITLE,
        "--body-file",
        "-",
    ], input_text=body)
    pr_number = parse_url_number(url, "pull")
    after = open_automation_prs(repo, branch_prefix)
    if len(after) != 1:
        raise PublishError("created_pr_readback_ambiguous")
    verified = verify_pr_exact(
        after[0],
        repo=repo,
        branch=candidate,
        expected_head_sha=commit_sha,
        inventory_rel=inventory_rel,
    )
    if int(verified["number"]) != pr_number:
        raise PublishError("created_pr_number_mismatch")
    if pr_ownership_marker_digest(str(verified.get("body") or "")) != inventory_digest:
        raise PublishError("created_pr_marker_mismatch")
    if extract_close_ref(str(verified.get("body") or "")) != issue_number:
        raise PublishError("created_pr_tracking_issue_reference_mismatch")
    publication.update({
        "action": "created_pr",
        "reason": "inventory changed and a reviewable change request was opened for the current source revision",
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
        try:
            supersede_stale_for_no_change(
                root=root,
                repo=args.repo,
                receipt=receipt,
                receipt_path=receipt_path,
                branch_prefix=args.branch,
                inventory_rel=inventory_rel,
            )
        except Exception as exc:  # noqa: BLE001 - preserve sanitized failure receipt
            message = sanitize_error(exc)
            receipt["publication"].update({"action": "failed", "error": message, "reason": message})
            write_receipt(receipt_path, receipt)
            print(f"FAIL publish health coverage inventory: {message}", file=sys.stderr)
            return 1
        write_receipt(receipt_path, receipt)
        print(json.dumps({
            "status": "no_change",
            "action": receipt["publication"]["action"],
            "receipt": str(receipt_path),
            "inventory_sha256": receipt["inventory"]["sha256"],
            "validation": receipt["validation"]["status"],
            "superseded_pr_number": receipt["publication"].get("superseded_pr_number"),
            "superseded_pr_url": receipt["publication"].get("superseded_pr_url"),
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
