#!/usr/bin/env python3
"""Validate the scheduled freshness import workflow review-handoff contract."""

import ast
from pathlib import Path
import sys


WORKFLOW = Path(".github/workflows/runtime-freshness-import.yml")
SCRIPT = Path("scripts/promote_runtime_freshness_import.py")


def string_fragments(node: ast.AST):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.JoinedStr):
        for value in node.values:
            yield from string_fragments(value)


def check_script() -> list[str]:
    errors: list[str] = []
    text = SCRIPT.read_text(encoding="utf-8")
    required = (
        "VERIFY = \"verify-release.yml\"",
        "expected_head_sha",
        "exact_release_state",
        "dispatch_if_missing=True",
        "actions/workflows/{workflow}/dispatches",
        "runtime-freshness-import-review",
        "runtime-freshness-import-issue",
        "Closes #",
        "\"pulls\"",
        "\"issues\"",
        "require_bot_owner(",
        "require_branch_tip(",
        "require_main_current(",
        "freshness_tracking_issue_is_pull_request",
        "freshness_review_body_closing_link_invalid",
        "scripts/local-reviewer.py verify-merge",
        "native approval alone is insufficient",
        "api_list_all(",
        "freshness_list_pagination_limit_exceeded",
        "freshness_list_page_invalid",
        "freshness_list_row_invalid",
        "freshness_list_row_duplicate",
        "\"type:task\"",
        "\"status:in-review\"",
        "## Goal",
        "## Scope",
        "## Acceptance Criteria",
        "## Expected Delivery",
        "## Expected Evidence",
        "## Doctor Impact",
        "request_review",
        "gira ticket review",
        "freshness_tracking_issue_gira_readiness_invalid",
        "freshness_tracking_issue_labels_invalid",
    )
    errors.extend(f"script missing marker: {marker}" for marker in required if marker not in text)
    forbidden_text = ("time.sleep", "exact_release_check(", "seen_pages", "freshness_list_page_duplicate")
    errors.extend(f"script retains forbidden marker: {marker}" for marker in forbidden_text if marker in text)
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return [*errors, f"script does not parse: {exc}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == "time" for alias in node.names):
                errors.append("script imports polling time module")
        elif isinstance(node, ast.ImportFrom):
            if any(alias.name == "land" for alias in node.names):
                errors.append("script imports candidate main writer land")
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else ""
            )
            if name in {"land", "exact_release_check", "sleep"}:
                errors.append(f"script calls forbidden helper {name}")
            if name == "git":
                fragments = [value for arg in node.args for value in string_fragments(arg)]
                if fragments and fragments[0] == "push" and any(
                    value in {"--delete", "--force", "-f"} or "main" in value
                    for value in fragments[1:]
                ):
                    errors.append("script pushes or deletes a forbidden ref")
            if name == "api":
                literals = [
                    arg.value for arg in node.args
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                ]
                if any(value in {"PATCH", "merge", "--auto"} for value in literals):
                    errors.append("script attempts merge, auto-merge, or PR mutation")
    return errors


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
    expected = {"actions: write", "contents: write", "issues: write", "pull-requests: write"}
    forbidden_workflow = (
        "secrets.", "gh pr ", "gh pr merge", "pr merge", "--force", "--delete",
        "runtime-freshness-pr-handoff.py", "allow_auto_merge", "/merge",
    )
    if actual != expected or any(marker in text for marker in forbidden_workflow):
        print("FAIL freshness import workflow permissions or merge/force/secret boundary", file=sys.stderr)
        return 1
    script_errors = check_script()
    if script_errors:
        print(f"FAIL freshness import promotion contract: {script_errors}", file=sys.stderr)
        return 1
    print("ok runtime freshness import workflow (review candidate PR, one-shot exact check, no main write)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
