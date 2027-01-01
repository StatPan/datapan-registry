#!/usr/bin/env python3
"""Offline tests for health coverage inventory observation and PR routing."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "publish-health-coverage-inventory.py"
SPEC = importlib.util.spec_from_file_location("publish_health_coverage_inventory", SCRIPT_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

REPO = "StatPan/datapan-registry"
BRANCH = "automation/health-coverage-inventory-refresh"
INVENTORY_REL = "data/health-coverage-inventory.json"
RUN_ID = "36650152644"
OBSERVED_AT = "2026-12-23T22:05:00Z"


def inventory_json(*, probed: int = 1, marker: str = "") -> str:
    return json.dumps(
        {
            "schema_version": "datapan.health-coverage-inventory.v1",
            "inventory_version": "2026.12.23-cadence-v1",
            "generated_at": "2026-12-23T02:20:00Z",
            "registry_recorded_at": "2026-12-23T01:54:52+09:00",
            "summary": {
                "total_registered_entries": 10,
                "data_go_kr_datasets": 9,
                "other_registered_sources": 1,
                "health_probed_entries": probed,
                "unprobed_entries": 10 - probed,
                "health_coverage_percent": round(probed * 10.0, 4),
                "marker": marker,
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ) + "\n"


def gira_ready_issue_body() -> str:
    return (
        f"{MODULE.ISSUE_MARKER}\n\n"
        "## Goal\nRoute the inventory observation through review.\n\n"
        "## Scope\n- Review `data/health-coverage-inventory.json`.\n\n"
        "## Acceptance Criteria\n- [ ] Reviewable PR links fresh evidence.\n\n"
        "## Expected Evidence\n- Validation receipt and diff artifact.\n\n"
        "## Doctor Impact\nNo change to Gira doctor or finish behavior.\n\n"
        "## Expected Delivery\nOpen or update the reviewable PR.\n\n"
        "## Review Guidance\nInspect the exact PR head and evidence.\n"
    )


class FakeGitHub:
    """In-memory mocked GitHub CLI backed by a real isolated local bare remote."""

    def __init__(self, *, remote: pathlib.Path, denied: set[str] | None = None) -> None:
        self.remote = remote
        self.calls: list[tuple[list[str], str | None]] = []
        self.prs: list[dict[str, object]] = []
        self.issues: list[dict[str, object]] = []
        self.denied = set(denied or ())
        self.secret_denied: set[str] = set()
        self.next_pr = 1
        self.next_issue = 1

    def remote_branch_sha(self, branch: str) -> str | None:
        result = subprocess.run(
            ["git", "--git-dir", str(self.remote), "rev-parse", "--verify", f"refs/heads/{branch}"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else None

    def _pr_row(self, pr: dict[str, object]) -> dict[str, object]:
        head = pr.get("headRefOid")
        if head is None:
            head = self.remote_branch_sha(str(pr["branch"]))
        return {
            "number": pr["number"],
            "url": pr["url"],
            "headRefOid": head,
            "headRefName": pr.get("headRefName", pr["branch"]),
            "baseRefName": pr.get("baseRefName", "main"),
            "isCrossRepository": pr.get("isCrossRepository", False),
            "headRepository": pr.get("headRepository", REPO),
            "author": pr.get("author"),
            "body": pr.get("body", ""),
            "title": pr.get("title", ""),
            "files": pr.get("files", [{"path": INVENTORY_REL}]),
        }

    def _issue_row(self, issue: dict[str, object]) -> dict[str, object]:
        return {
            "number": issue["number"],
            "title": issue["title"],
            "state": issue.get("state", "OPEN"),
            "url": issue["url"],
            "author": issue.get("author"),
            "labels": [{"name": label} for label in issue.get("labels", [])],
            "body": issue.get("body", ""),
        }

    def _deny(self, key: str) -> None:
        if key in self.denied:
            if key in self.secret_denied:
                raise MODULE.PublishError(
                    "gh pr create failed: Authorization: Bearer abc123 token=supersecret "
                    "https://x-access-token:ghp_SECRETTOKEN@github.com"
                )
            raise MODULE.PublishError(f"gh {key.replace(':', ' ')} failed (exit 1)")

    def __call__(self, args: list[str], *, input_text: str | None = None) -> str:
        args = list(args)
        self.calls.append((args, input_text))
        if args[:2] == ["pr", "merge"]:
            raise AssertionError(f"auto-merge must never be requested: {args}")
        if args[:2] == ["pr", "list"]:
            self._deny("pr:list")
            branch = args[args.index("--head") + 1] if "--head" in args else None
            rows = [
                self._pr_row(pr) for pr in self.prs
                if pr.get("state", "open") == "open" and (branch is None or pr["branch"] == branch)
            ]
            return json.dumps(rows)
        if args[:2] == ["pr", "close"]:
            self._deny("pr:close")
            number = int(args[2])
            for pr in self.prs:
                if pr["number"] == number:
                    pr["state"] = "closed"
                    if "--comment" in args:
                        pr["close_comment"] = args[args.index("--comment") + 1]
                    return ""
            raise AssertionError(f"unknown PR close target: {number}")
        if args[:2] == ["issue", "list"]:
            self._deny("issue:list")
            rows = [self._issue_row(issue) for issue in self.issues if str(issue.get("state", "OPEN")).lower() == "open"]
            return json.dumps(rows)
        if args[:2] == ["issue", "view"]:
            self._deny("issue:view")
            number = int(args[2])
            for issue in self.issues:
                if issue["number"] == number:
                    return json.dumps(self._issue_row(issue))
            raise AssertionError(f"unknown issue: {number}")
        if args[:2] == ["issue", "create"]:
            self._deny("issue:create")
            title = args[args.index("--title") + 1]
            labels = [
                args[index + 1]
                for index, value in enumerate(args)
                if value == "--label" and index + 1 < len(args)
            ]
            number = self.next_issue
            self.next_issue += 1
            url = f"https://github.com/{REPO}/issues/{number}"
            self.issues.append({
                "number": number,
                "title": title,
                "url": url,
                "author": {"is_bot": True, "login": "app/github-actions"},
                "labels": labels,
                "body": input_text or "",
                "state": "OPEN",
            })
            return url
        if args[:2] == ["pr", "create"]:
            self._deny("pr:create")
            head = args[args.index("--head") + 1]
            base = args[args.index("--base") + 1]
            title = args[args.index("--title") + 1]
            if base != "main":
                raise AssertionError(f"PR base must be main: {base}")
            number = self.next_pr
            self.next_pr += 1
            url = f"https://github.com/{REPO}/pull/{number}"
            self.prs.append({
                "number": number,
                "url": url,
                "title": title,
                "body": input_text or "",
                "branch": head,
                "state": "open",
                "headRefOid": None,
                "baseRefName": "main",
                "isCrossRepository": False,
                "headRepository": REPO,
                "author": {"is_bot": True, "login": "app/github-actions"},
                "files": [{"path": INVENTORY_REL}],
            })
            return url
        if args[:2] == ["pr", "edit"]:
            self._deny("pr:edit")
            number = int(args[2])
            for pr in self.prs:
                if pr["number"] == number:
                    pr["body"] = input_text or ""
                    return ""
            raise AssertionError(f"unknown PR edit target: {number}")
        raise AssertionError(f"unexpected gh command: {args}")


class HealthCoverageInventoryPublisherTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = pathlib.Path(temp.name)
        self.root = self.workspace / "repo"
        self.remote = self.workspace / "remote.git"
        self.staging = self.workspace / "health-coverage-inventory-observation"
        self.staging.mkdir()
        self.root.mkdir()
        self.git(self.workspace, "init", "--bare", "-q", str(self.remote))
        self.git(self.root, "init", "-q")
        self.git(self.root, "branch", "-M", "main")
        self.baseline_bytes = inventory_json(probed=1).encode("utf-8")
        self.inventory = self.root / INVENTORY_REL
        self.inventory.parent.mkdir(parents=True)
        self.inventory.write_bytes(self.baseline_bytes)
        self.baseline = self.staging / "baseline.json"
        self.baseline.write_bytes(self.baseline_bytes)
        self.receipt = self.staging / "observation-receipt.json"
        self.diff = self.staging / "inventory.diff"
        self.git(self.root, "add", INVENTORY_REL)
        self.git(
            self.root,
            "-c", "user.name=Test",
            "-c", "user.email=test@example.invalid",
            "commit", "-q", "-m", "initial inventory",
        )
        self.main_sha = self.git(self.root, "rev-parse", "HEAD").strip()
        self.git(self.root, "remote", "add", "origin", str(self.remote))
        self.git(self.root, "push", "-q", "origin", "main")

    def git(self, cwd: pathlib.Path, *args: str) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(result.returncode, 0, f"git {args} failed: {result.stderr}")
        return result.stdout

    def arguments(self, **overrides: object) -> list[str]:
        checks = overrides.pop(
            "validation_checks",
            [
                "python3 scripts/validate-registry-endpoint-urls.py --check-ratchet",
                "python3 scripts/generate-health-coverage-inventory.py --write --assert-gates",
                "python3 scripts/generate-health-coverage-inventory.py --check --assert-gates",
            ],
        )
        results = overrides.pop(
            "validation_results",
            [
                "url_ratchet_exit_code=0",
                "generate_write_exit_code=0",
                "generate_check_exit_code=0",
            ],
        )
        values: dict[str, object] = {
            "root": str(self.root),
            "repo": REPO,
            "inventory": str(self.inventory),
            "baseline": str(self.baseline),
            "receipt": str(self.receipt),
            "diff": str(self.diff),
            "run_id": RUN_ID,
            "run_attempt": "1",
            "event_name": "schedule",
            "source_ref": "refs/heads/main",
            "source_sha": self.main_sha,
            "observed_at": OBSERVED_AT,
            "registry_recorded_at": "2026-12-23T01:54:52+09:00",
            "validation_status": "passed",
            "validation_exit_code": "0",
            "branch": BRANCH,
            "artifact_name": f"health-coverage-inventory-observation-{RUN_ID}-1",
        }
        values.update(overrides)
        argv = [
            "--root", str(values["root"]),
            "--repo", str(values["repo"]),
            "--inventory", str(values["inventory"]),
            "--baseline", str(values["baseline"]),
            "--receipt", str(values["receipt"]),
            "--diff", str(values["diff"]),
            "--run-id", str(values["run_id"]),
            "--run-attempt", str(values["run_attempt"]),
            "--event-name", str(values["event_name"]),
            "--source-ref", str(values["source_ref"]),
            "--source-sha", str(values["source_sha"]),
            "--observed-at", str(values["observed_at"]),
            "--registry-recorded-at", str(values["registry_recorded_at"]),
            "--validation-status", str(values["validation_status"]),
            "--validation-exit-code", str(values["validation_exit_code"]),
            "--branch", str(values["branch"]),
        ]
        if values["artifact_name"] is not None:
            argv.extend(["--artifact-name", str(values["artifact_name"])])
        for check in checks:
            argv.extend(["--validation-check", str(check)])
        for result_item in results:
            argv.extend(["--validation-result", str(result_item)])
        return argv

    def invoke(self, fake: FakeGitHub, **overrides: object) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(MODULE, "gh", fake), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = MODULE.main(self.arguments(**overrides))
        return code, stdout.getvalue(), stderr.getvalue()

    def read_receipt(self) -> dict[str, object]:
        return json.loads(self.receipt.read_text(encoding="utf-8"))

    def remote_file(self, ref: str, path: str) -> bytes:
        return subprocess.run(
            ["git", "--git-dir", str(self.remote), "show", f"{ref}:{path}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout

    def remote_branch_sha(self, branch: str) -> str:
        return self.git(self.remote, "rev-parse", f"refs/heads/{branch}").strip()

    def candidate_branch(self, generated: bytes, main_sha: str | None = None) -> str:
        return MODULE.candidate_branch(
            BRANCH,
            main_sha or self.main_sha,
            hashlib.sha256(generated).hexdigest(),
        )

    def push_main_commit(self, files: dict[str, str], message: str) -> str:
        for rel, content in files.items():
            target = self.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.git(self.root, "add", *files)
        self.git(
            self.root,
            "-c", "user.name=Test",
            "-c", "user.email=test@example.invalid",
            "commit", "-q", "-m", message,
        )
        new_sha = self.git(self.root, "rev-parse", "HEAD").strip()
        self.git(self.root, "push", "-q", "origin", "main")
        return new_sha

    def push_remote_only_main_commit(self, files: dict[str, str], message: str, *, name: str) -> str:
        clone = self.workspace / name
        self.git(self.workspace, "clone", "-q", str(self.remote), str(clone))
        self.git(clone, "checkout", "-q", "main")
        for rel, content in files.items():
            target = clone / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.git(clone, "add", *files)
        self.git(
            clone,
            "-c", "user.name=Test",
            "-c", "user.email=test@example.invalid",
            "commit", "-q", "-m", message,
        )
        self.git(clone, "push", "-q", "origin", "main")
        return self.git(clone, "rev-parse", "HEAD").strip()

    def create_open_pr_via_first_run(self, fake: FakeGitHub) -> tuple[pathlib.Path, bytes]:
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        return self.inventory, generated

    def test_changed_path_creates_verified_reviewable_pr_without_rewriting_main(self) -> None:
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        fake = FakeGitHub(remote=self.remote)
        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "changed"', stdout)
        self.assertEqual(self.inventory.read_bytes(), generated)
        self.assertEqual(self.baseline.read_bytes(), self.baseline_bytes)
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD").strip(), self.main_sha)
        self.assertEqual(self.git(self.root, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")

        receipt = self.read_receipt()
        self.assertEqual(receipt["schema_version"], "datapan.health-coverage-inventory-observation.v1")
        self.assertEqual(receipt["run_id"], RUN_ID)
        self.assertEqual(receipt["source"], {"event": "schedule", "ref": "refs/heads/main", "sha": self.main_sha})
        self.assertEqual(receipt["observed_at"], OBSERVED_AT)
        self.assertEqual(receipt["inventory"]["sha256"], hashlib.sha256(generated).hexdigest())
        self.assertEqual(receipt["inventory"]["baseline_sha256"], hashlib.sha256(self.baseline_bytes).hexdigest())
        self.assertEqual(receipt["validation"]["status"], "passed")
        self.assertEqual(receipt["validation"]["exit_code"], 0)
        self.assertEqual(len(receipt["validation"]["checks"]), 3)
        self.assertEqual(receipt["validation"]["results"][0], "url_ratchet_exit_code=0")
        self.assertEqual(receipt["change"]["status"], "changed")
        self.assertTrue(receipt["change"]["changed"])
        self.assertEqual(receipt["change"]["diff"]["path"], "inventory.diff")
        self.assertEqual(receipt["change"]["diff"]["sha256"], hashlib.sha256(self.diff.read_bytes()).hexdigest())
        publication = receipt["publication"]
        self.assertEqual(publication["action"], "created_pr")
        self.assertFalse(publication["auto_merge"])
        self.assertFalse(publication["push_main"])
        candidate = self.candidate_branch(generated)
        self.assertEqual(publication["branch"], candidate)
        self.assertEqual(publication["pr_number"], 1)
        self.assertEqual(publication["issue_number"], 1)
        self.assertRegex(str(publication["commit_sha"]), r"^[0-9a-f]{40}$")

        self.assertEqual(self.remote_file(f"refs/heads/{candidate}", INVENTORY_REL), generated)
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(len(fake.issues), 1)
        pr_body = str(fake.prs[0]["body"])
        commit_sha = str(publication["commit_sha"])
        self.assertIn(MODULE.PR_MARKER_TEMPLATE.format(digest=hashlib.sha256(generated).hexdigest()), pr_body)
        self.assertIn("Closes #1", pr_body)
        self.assertIn("gira ticket review 1", pr_body)
        self.assertIn("gira ticket finish 1", pr_body)
        self.assertIn("independent review receipt (mandatory)".lower(), pr_body.lower())
        self.assertIn("GITHUB_TOKEN", pr_body)
        self.assertIn("Do not add or substitute credentials", pr_body)
        self.assertIn("auto-merge", pr_body)
        self.assertIn(
            f"gh workflow run verify-release.yml --ref {candidate} -f expected_head_sha={commit_sha}",
            pr_body,
        )
        self.assertIn("scripts/local-reviewer.py verify-merge", pr_body)
        self.assertIn(f"--head-sha {commit_sha}", pr_body)
        self.assertIn("--evidence <independent-review-evidence.json>", pr_body)
        self.assertIn("Native GitHub approval alone is not sufficient", pr_body)
        self.assertIn("gira ticket review 1", pr_body)
        self.assertIn("gira ticket finish 1", pr_body)
        self.assertIn(f"--expect-head {commit_sha} --dry-run", pr_body)
        self.assertIn(f"--expect-head {commit_sha} --apply", pr_body)
        issue_body = str(fake.issues[0]["body"])
        self.assertIn(MODULE.ISSUE_MARKER, issue_body)
        self.assertIn(hashlib.sha256(generated).hexdigest(), issue_body)
        self.assertIn("independent Gira review", issue_body)
        for heading in ("## Goal", "## Scope", "## Acceptance Criteria", "## Doctor Impact"):
            self.assertIn(heading, issue_body)
        self.assertEqual(fake.issues[0]["labels"], ["type:task", "status:ready"])
        issue_create_call = next(call for call in fake.calls if call[0][:2] == ["issue", "create"])
        self.assertIn("type:task", issue_create_call[0])
        self.assertIn("status:ready", issue_create_call[0])

    def test_unchanged_path_retains_receipt_without_branch_and_leaves_unrelated_pr_open(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        fake.prs.append({
            "number": 9,
            "url": f"https://github.com/{REPO}/pull/9",
            "title": "Unrelated open change",
            "body": "Closes #99\n",
            "branch": "feature/unrelated",
            "state": "open",
            "headRefOid": "9" * 40,
            "baseRefName": "main",
            "isCrossRepository": False,
            "headRepository": REPO,
            "author": {"is_bot": False, "login": "unrelated-user"},
            "files": [{"path": "README.md"}],
        })
        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "no_change"', stdout)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][0][:2], ["pr", "list"])
        self.assertEqual(fake.calls[0][0][-4:-2], ["--limit", "100"])
        receipt = self.read_receipt()
        self.assertEqual(receipt["change"]["status"], "no_change")
        self.assertFalse(receipt["change"]["changed"])
        self.assertEqual(receipt["change"]["diff"]["status"], "no_change")
        self.assertFalse(self.diff.exists())
        self.assertEqual(receipt["publication"]["action"], "none")
        self.assertEqual(receipt["publication"]["reason"], "inventory_unchanged")
        self.assertEqual(receipt["inventory"]["sha256"], hashlib.sha256(self.baseline_bytes).hexdigest())
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)
        refs = self.git(self.remote, "for-each-ref", "--format=%(refname)").splitlines()
        self.assertEqual(refs, ["refs/heads/main"])
        self.assertEqual(self.git(self.root, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertNotIn("close_comment", fake.prs[0])
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_duplicate_path_reuses_verified_open_pr_without_new_commit_issue_or_pr(self) -> None:
        _, generated = self.create_open_pr_via_first_run(FakeGitHub(remote=self.remote))
        fake = FakeGitHub(remote=self.remote)
        # Rebuild the same verified fake state from the remote branch.
        first_receipt = self.read_receipt()
        candidate = self.candidate_branch(generated)
        fake.prs.append({
            "number": 1,
            "url": f"https://github.com/{REPO}/pull/1",
            "title": MODULE.PR_TITLE,
            "body": (
                f"{MODULE.PR_MARKER_TEMPLATE.format(digest=hashlib.sha256(generated).hexdigest())}\n\n"
                f"Closes #1\n\n"
                f"{MODULE.render_artifact_block(f'health-coverage-inventory-observation-{RUN_ID}-1', run_id=RUN_ID, run_attempt='1')}\n"
            ),
            "branch": candidate,
            "state": "open",
            "headRefOid": None,
            "baseRefName": "main",
            "isCrossRepository": False,
            "headRepository": REPO,
            "author": {"is_bot": True, "login": "app/github-actions"},
            "files": [{"path": INVENTORY_REL}],
        })
        fake.issues.append({
            "number": 1,
            "title": MODULE.ISSUE_TITLE,
            "url": f"https://github.com/{REPO}/issues/1",
            "author": {"is_bot": True, "login": "app/github-actions"},
            "body": gira_ready_issue_body(),
            "labels": ["type:task", "status:ready"],
            "state": "OPEN",
        })
        fake.next_pr = 2
        fake.next_issue = 2
        remote_sha = self.remote_branch_sha(candidate)
        self.assertEqual(remote_sha, first_receipt["publication"]["commit_sha"])

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "changed"', stdout)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "reused_pr")
        self.assertEqual(receipt["publication"]["pr_number"], 1)
        self.assertEqual(receipt["publication"]["issue_number"], 1)
        self.assertEqual(receipt["publication"]["commit_sha"], remote_sha)
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(len(fake.issues), 1)
        self.assertEqual(self.remote_branch_sha(candidate), remote_sha)
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(fake.calls[0][0][:2], ["pr", "list"])
        self.assertEqual(fake.calls[1][0][:2], ["issue", "view"])

    def test_reused_pr_refreshes_fresh_receipt_and_diff_artifact_preserving_human_text(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        old_run_id = "801001"
        old_artifact = f"health-coverage-inventory-observation-{old_run_id}-1"
        code, _, stderr = self.invoke(
            fake, run_id=old_run_id, run_attempt="1", artifact_name=old_artifact
        )
        self.assertEqual(code, 0, stderr)
        candidate = self.candidate_branch(generated)
        remote_sha = self.remote_branch_sha(candidate)
        old_body = str(fake.prs[0]["body"])
        self.assertEqual(old_body.count(old_artifact), 2)
        human_body = old_body.replace(
            MODULE.ARTIFACT_BLOCK_END,
            "Human note inside block: keep this too.\n" + MODULE.ARTIFACT_BLOCK_END,
            1,
        ) + "\nHuman reviewer note: preserve this exact text.\n"
        fake.prs[0]["body"] = human_body
        fake.calls.clear()

        new_run_id = "801002"
        new_artifact = f"health-coverage-inventory-observation-{new_run_id}-2"
        code, stdout, stderr = self.invoke(
            fake, run_id=new_run_id, run_attempt="2", artifact_name=new_artifact
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "changed"', stdout)
        receipt = self.read_receipt()
        self.assertEqual(receipt["run_id"], new_run_id)
        self.assertEqual(receipt["publication"]["action"], "reused_pr")
        self.assertIn("refreshed", str(receipt["publication"]["reason"]))
        updated_body = str(fake.prs[0]["body"])
        self.assertIn(new_artifact, updated_body)
        self.assertNotIn(old_artifact, updated_body)
        self.assertEqual(updated_body.count(new_artifact), 2)
        self.assertIn("Human reviewer note: preserve this exact text.", updated_body)
        self.assertIn("Human note inside block: keep this too.", updated_body)
        self.assertIn(f"Observation run: `{new_run_id}` attempt `2`", updated_body)
        self.assertNotIn(f"Observation run: `{old_run_id}` attempt `1`", updated_body)
        self.assertIn("## Validation checks", updated_body)
        self.assertIn("Closes #1", updated_body)
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertEqual(len(fake.issues), 1)
        self.assertEqual(self.remote_branch_sha(candidate), remote_sha)
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)
        self.assertTrue(any(call[0][:2] == ["pr", "edit"] for call in fake.calls))

    def test_reused_pr_artifact_refresh_fails_closed_when_pr_edit_denied(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        old_artifact = "health-coverage-inventory-observation-801001-1"
        code, _, stderr = self.invoke(
            fake, run_id="801001", run_attempt="1", artifact_name=old_artifact
        )
        self.assertEqual(code, 0, stderr)
        candidate = self.candidate_branch(generated)
        remote_sha = self.remote_branch_sha(candidate)
        original_body = str(fake.prs[0]["body"]) + "\nHuman reviewer note: preserve this exact text.\n"
        fake.prs[0]["body"] = original_body
        fake.denied.add("pr:edit")
        fake.calls.clear()

        new_artifact = "health-coverage-inventory-observation-801002-2"
        code, stdout, stderr = self.invoke(
            fake, run_id="801002", run_attempt="2", artifact_name=new_artifact
        )
        self.assertEqual(code, 1)
        self.assertIn("gh pr edit failed", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertIn("gh pr edit failed", str(receipt["publication"]["error"]))
        self.assertEqual(fake.prs[0]["body"], original_body)
        self.assertIn(old_artifact, str(fake.prs[0]["body"]))
        self.assertNotIn(new_artifact, str(fake.prs[0]["body"]))
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(len(fake.issues), 1)
        self.assertEqual(self.remote_branch_sha(candidate), remote_sha)
        self.assertFalse(any(call[0][:2] == ["pr", "create"] for call in fake.calls))
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_pr_body_marker_alone_is_not_trusted_when_remote_head_bytes_differ(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated1 = self.create_open_pr_via_first_run(fake)
        first_branch = self.candidate_branch(generated1)
        first_sha = self.remote_branch_sha(first_branch)
        generated2 = inventory_json(probed=3, marker="newer").encode("utf-8")
        self.inventory.write_bytes(generated2)
        # A marker alone must not make the publisher trust or close the old candidate.
        fake.prs[0]["body"] = (
            f"{MODULE.PR_MARKER_TEMPLATE.format(digest=hashlib.sha256(generated2).hexdigest())}\n\nCloses #1\n"
        )

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("automation_pr_marker_bytes_mismatch", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertIn("automation_pr_marker_bytes_mismatch", str(receipt["publication"]["error"]))
        self.assertEqual(self.remote_branch_sha(first_branch), first_sha)
        self.assertEqual(self.remote_file(f"refs/heads/{first_branch}", INVENTORY_REL), generated1)
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertNotIn("close_comment", fake.prs[0])
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_stale_pr_body_without_marker_fails_closed_without_closing_pr(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        first_branch = self.candidate_branch(generated)
        first_sha = self.remote_branch_sha(first_branch)
        fake.prs[0]["body"] = "Closes #1\n"
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("pr_ownership_marker_missing_or_ambiguous", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertNotIn("close_comment", fake.prs[0])
        self.assertEqual(self.remote_branch_sha(first_branch), first_sha)
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_partial_branch_push_recovers_idempotently_after_denied_issue_creation(self) -> None:
        generated = inventory_json(probed=2).encode("utf-8")
        candidate = self.candidate_branch(generated)
        self.inventory.write_bytes(generated)
        fake = FakeGitHub(remote=self.remote, denied={"issue:create"})
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("gh issue create failed", stderr)
        failed_receipt = self.read_receipt()
        self.assertEqual(failed_receipt["publication"]["action"], "failed")
        self.assertIn("gh issue create failed", str(failed_receipt["publication"]["error"]))
        first_remote_sha = self.remote_branch_sha(candidate)
        self.assertEqual(self.remote_file(f"refs/heads/{candidate}", INVENTORY_REL), generated)
        self.assertEqual(fake.prs, [])
        self.assertEqual(fake.issues, [])

        fake.denied.clear()
        fake.calls.clear()
        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "changed"', stdout)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "created_pr")
        self.assertEqual(receipt["publication"]["commit_sha"], first_remote_sha)
        self.assertEqual(self.remote_branch_sha(candidate), first_remote_sha)
        self.assertEqual(receipt["publication"]["branch"], candidate)
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(len(fake.issues), 1)
        self.assertIn("Closes #1", str(fake.prs[0]["body"]))

    def test_partial_branch_and_issue_recover_idempotently_after_denied_pr_creation(self) -> None:
        generated = inventory_json(probed=2).encode("utf-8")
        candidate = self.candidate_branch(generated)
        self.inventory.write_bytes(generated)
        fake = FakeGitHub(remote=self.remote, denied={"pr:create"})
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("gh pr create failed", stderr)
        first_remote_sha = self.remote_branch_sha(candidate)
        self.assertEqual(len(fake.issues), 1)
        self.assertEqual(fake.prs, [])
        failed_receipt = self.read_receipt()
        self.assertEqual(failed_receipt["publication"]["action"], "failed")
        self.assertEqual(failed_receipt["publication"]["issue_number"], 1)

        fake.denied.clear()
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "created_pr")
        self.assertEqual(receipt["publication"]["issue_number"], 1)
        self.assertEqual(receipt["publication"]["commit_sha"], first_remote_sha)
        self.assertEqual(self.remote_branch_sha(candidate), first_remote_sha)
        self.assertEqual(len(fake.issues), 1)
        self.assertEqual(len(fake.prs), 1)

    def test_negative_cross_repo_pr_fails_closed(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        self.create_open_pr_via_first_run(fake)
        fake.prs[0]["headRepository"] = "Elsewhere/datapan-registry"
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("pr_head_repository_mismatch", stderr)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertIn("pr_head_repository_mismatch", str(receipt["publication"]["error"]))
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(len(fake.issues), 1)

    def test_negative_wrong_base_branch_fails_closed(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        self.create_open_pr_via_first_run(fake)
        fake.prs[0]["baseRefName"] = "release"
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("pr_base_branch_mismatch", stderr)
        self.assertEqual(self.read_receipt()["publication"]["action"], "failed")

    def test_negative_extra_pr_changed_file_fails_closed(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        self.create_open_pr_via_first_run(fake)
        fake.prs[0]["files"] = [{"path": INVENTORY_REL}, {"path": "README.md"}]
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("pr_changed_files_mismatch", stderr)
        self.assertEqual(self.read_receipt()["publication"]["action"], "failed")

    def test_negative_closed_tracking_issue_fails_closed(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        self.create_open_pr_via_first_run(fake)
        fake.issues[0]["state"] = "CLOSED"
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("tracking_issue_not_open", stderr)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertIn("tracking_issue_not_open", str(receipt["publication"]["error"]))
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(len(fake.issues), 1)

    def test_negative_remote_branch_with_unrelated_work_is_not_overwritten(self) -> None:
        generated = inventory_json(probed=2).encode("utf-8")
        candidate = self.candidate_branch(generated)
        clone = self.workspace / "clone"
        self.git(self.workspace, "clone", "-q", str(self.remote), str(clone))
        self.git(clone, "checkout", "-q", "main")
        self.git(clone, "checkout", "-q", "-b", candidate)
        (clone / "README.md").write_text("unrelated work\n", encoding="utf-8")
        self.git(clone, "add", "README.md")
        self.git(
            clone,
            "-c", "user.name=Test",
            "-c", "user.email=test@example.invalid",
            "commit", "-q", "-m", "unrelated work",
        )
        self.git(clone, "push", "-q", "origin", candidate)
        unrelated_sha = self.remote_branch_sha(candidate)

        self.inventory.write_bytes(generated)
        fake = FakeGitHub(remote=self.remote)
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("remote_branch_changed_files_mismatch", stderr)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(self.remote_branch_sha(candidate), unrelated_sha)
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)
        self.assertEqual(fake.prs, [])
        self.assertEqual(fake.issues, [])

    def test_main_source_change_supersedes_open_pr_and_new_candidate_includes_latest_source(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated1 = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated1)
        old_sha = self.remote_branch_sha(old_branch)
        new_main = self.push_main_commit({"README.md": "source change B\n"}, "advance main to B")
        self.assertNotEqual(new_main, self.main_sha)
        generated2 = inventory_json(probed=3, marker="after-b").encode("utf-8")
        self.inventory.write_bytes(generated2)
        new_branch = self.candidate_branch(generated2, new_main)
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake, source_sha=new_main)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "changed"', stdout)
        receipt = self.read_receipt()
        publication = receipt["publication"]
        self.assertEqual(publication["action"], "created_pr")
        self.assertEqual(publication["branch"], new_branch)
        self.assertEqual(publication["superseded_pr_number"], 1)
        self.assertTrue(publication["review_invalidated"])
        self.assertIn("source revision changed", str(publication["superseded_reason"]))
        new_sha = str(publication["commit_sha"])
        self.assertNotEqual(new_sha, old_sha)
        self.assertEqual(self.remote_branch_sha(new_branch), new_sha)
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertEqual(self.remote_branch_sha("main"), new_main)
        self.assertEqual(self.remote_file(f"refs/heads/{new_branch}", INVENTORY_REL), generated2)
        self.assertEqual(self.remote_file(f"refs/heads/{old_branch}", INVENTORY_REL), generated1)
        self.assertTrue(MODULE.is_ancestor(self.root, new_main, new_sha))
        self.assertFalse(MODULE.is_ancestor(self.root, new_main, old_sha))
        self.assertEqual(
            self.git(self.root, "diff", "--name-only", new_main, new_sha).splitlines(),
            [INVENTORY_REL],
        )
        self.assertEqual(len(fake.prs), 2)
        self.assertEqual(len(fake.issues), 1)
        old_pr, new_pr = fake.prs
        self.assertEqual(old_pr["state"], "closed")
        self.assertIn("review invalidated", str(old_pr.get("close_comment", "")))
        self.assertEqual(new_pr["state"], "open")
        self.assertEqual(new_pr["branch"], new_branch)
        self.assertIn(MODULE.PR_MARKER_TEMPLATE.format(digest=hashlib.sha256(generated2).hexdigest()), str(new_pr["body"]))
        self.assertIn(f"--head-sha {new_sha}", str(new_pr["body"]))
        self.assertTrue(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_main_source_change_with_same_inventory_rebuilds_candidate_on_new_main(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated)
        old_sha = self.remote_branch_sha(old_branch)
        new_main = self.push_main_commit(
            {"README.md": "source change without inventory drift\n"}, "advance main to B"
        )
        self.assertNotEqual(new_main, self.main_sha)
        new_branch = self.candidate_branch(generated, new_main)
        self.assertNotEqual(new_branch, old_branch)
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake, source_sha=new_main)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "changed"', stdout)
        receipt = self.read_receipt()
        publication = receipt["publication"]
        self.assertEqual(publication["action"], "created_pr")
        self.assertEqual(publication["branch"], new_branch)
        self.assertEqual(publication["superseded_pr_number"], 1)
        self.assertTrue(publication["review_invalidated"])
        self.assertIn("source revision changed", str(publication["superseded_reason"]))
        new_sha = str(publication["commit_sha"])
        self.assertNotEqual(new_sha, old_sha)
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertEqual(self.remote_branch_sha(new_branch), new_sha)
        self.assertEqual(self.remote_file(f"refs/heads/{old_branch}", INVENTORY_REL), generated)
        self.assertEqual(self.remote_file(f"refs/heads/{new_branch}", INVENTORY_REL), generated)
        self.assertTrue(MODULE.is_ancestor(self.root, new_main, new_sha))
        self.assertFalse(MODULE.is_ancestor(self.root, new_main, old_sha))
        self.assertEqual(self.git(self.root, "rev-parse", f"{new_sha}^").strip(), new_main)
        self.assertEqual(self.git(self.root, "diff", "--name-only", new_main, new_sha).splitlines(), [INVENTORY_REL])
        self.assertEqual(self.remote_branch_sha("main"), new_main)
        self.assertEqual(len(fake.prs), 2)
        self.assertEqual(fake.prs[0]["state"], "closed")
        self.assertEqual(fake.prs[1]["state"], "open")
        self.assertEqual(fake.prs[1]["branch"], new_branch)
        self.assertIn(f"--head-sha {new_sha}", str(fake.prs[1]["body"]))

    def test_inventory_change_same_main_supersedes_stale_pr_with_new_immutable_candidate(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated1 = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated1)
        old_sha = self.remote_branch_sha(old_branch)
        generated2 = inventory_json(probed=4, marker="newer-than-pr").encode("utf-8")
        self.inventory.write_bytes(generated2)
        new_branch = self.candidate_branch(generated2)
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "changed"', stdout)
        receipt = self.read_receipt()
        publication = receipt["publication"]
        self.assertEqual(publication["action"], "created_pr")
        self.assertEqual(publication["branch"], new_branch)
        self.assertEqual(publication["superseded_pr_number"], 1)
        self.assertTrue(publication["review_invalidated"])
        self.assertIn("inventory observation changed", str(publication["superseded_reason"]))
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertEqual(self.remote_file(f"refs/heads/{old_branch}", INVENTORY_REL), generated1)
        self.assertEqual(self.remote_file(f"refs/heads/{new_branch}", INVENTORY_REL), generated2)
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)
        self.assertEqual(len(fake.prs), 2)
        old_pr, new_pr = fake.prs
        self.assertEqual(old_pr["state"], "closed")
        self.assertIn("inventory observation changed", str(old_pr.get("close_comment", "")))
        self.assertEqual(new_pr["state"], "open")
        self.assertEqual(new_pr["branch"], new_branch)

    def test_no_change_supersedes_verified_stale_open_pr(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated)
        old_sha = self.remote_branch_sha(old_branch)
        new_main = self.push_main_commit({"README.md": "main moved before revert\n"}, "advance main to B")
        self.assertNotEqual(new_main, self.main_sha)
        self.inventory.write_bytes(self.baseline_bytes)
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake, source_sha=new_main)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "no_change"', stdout)
        self.assertIn('"action": "superseded_pr"', stdout)
        receipt = self.read_receipt()
        publication = receipt["publication"]
        self.assertEqual(receipt["change"]["status"], "no_change")
        self.assertEqual(publication["action"], "superseded_pr")
        self.assertEqual(publication["superseded_pr_number"], 1)
        self.assertEqual(publication["pr_number"], 1)
        self.assertEqual(publication["branch"], old_branch)
        self.assertTrue(publication["review_invalidated"])
        self.assertIn("no-change", str(publication["reason"]))
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertEqual(self.remote_branch_sha("main"), new_main)
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD").strip(), new_main)
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(fake.prs[0]["state"], "closed")
        self.assertIn("no-change", str(fake.prs[0].get("close_comment", "")))
        self.assertEqual(len(fake.issues), 1)
        self.assertFalse(any(call[0][:2] == ["pr", "create"] for call in fake.calls))
        self.assertTrue(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_no_change_unverifiable_stale_pr_fails_closed_without_closing(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated)
        old_sha = self.remote_branch_sha(old_branch)
        self.inventory.write_bytes(self.baseline_bytes)
        fake.prs[0]["body"] = "Closes #1\n"
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("pr_ownership_marker_missing_or_ambiguous", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertNotIn("close_comment", fake.prs[0])
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_current_main_mismatch_fails_closed_before_close_or_push(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated1 = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated1)
        old_sha = self.remote_branch_sha(old_branch)
        new_remote_main = self.push_remote_only_main_commit(
            {"README.md": "remote main changed\n"}, "remote main race", name="race-clone"
        )
        self.assertNotEqual(new_remote_main, self.main_sha)
        generated2 = inventory_json(probed=5, marker="race").encode("utf-8")
        self.inventory.write_bytes(generated2)
        new_branch = self.candidate_branch(generated2, self.main_sha)
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("current_main_mismatch", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertNotIn("close_comment", fake.prs[0])
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertIsNone(fake.remote_branch_sha(new_branch))
        self.assertEqual(self.remote_branch_sha("main"), new_remote_main)

    def test_no_change_current_main_mismatch_fails_closed(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated)
        old_sha = self.remote_branch_sha(old_branch)
        new_remote_main = self.push_remote_only_main_commit(
            {"README.md": "remote main changed\n"}, "remote main race", name="race-no-change-clone"
        )
        self.inventory.write_bytes(self.baseline_bytes)
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("current_main_mismatch", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["change"]["status"], "no_change")
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertNotIn("close_comment", fake.prs[0])
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertEqual(self.remote_branch_sha("main"), new_remote_main)

    def test_negative_wrong_commit_author_fails_closed_without_closing(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated1 = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated1)
        old_sha = self.remote_branch_sha(old_branch)
        clone = self.workspace / "author-clone"
        self.git(self.workspace, "clone", "-q", str(self.remote), str(clone))
        self.git(clone, "checkout", "-q", "-b", old_branch, f"origin/{old_branch}")
        tampered = inventory_json(probed=6, marker="wrong-author").encode("utf-8")
        (clone / INVENTORY_REL).write_bytes(tampered)
        self.git(clone, "add", INVENTORY_REL)
        self.git(
            clone,
            "-c", "user.name=Not Bot",
            "-c", "user.email=not-bot@example.invalid",
            "commit", "-q", "-m", "not automation",
        )
        self.git(clone, "push", "-q", "origin", old_branch)
        new_sha = self.remote_branch_sha(old_branch)
        self.assertNotEqual(new_sha, old_sha)
        fake.prs[0]["body"] = (
            f"{MODULE.PR_MARKER_TEMPLATE.format(digest=hashlib.sha256(tampered).hexdigest())}\n\nCloses #1\n"
        )
        fake.prs[0]["headRefOid"] = None
        self.inventory.write_bytes(tampered)
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("automation_pr_commit_identity_mismatch", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertNotIn("close_comment", fake.prs[0])
        self.assertEqual(self.remote_branch_sha(old_branch), new_sha)
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_denied_pr_close_fails_visible_without_replacement(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated1 = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated1)
        old_sha = self.remote_branch_sha(old_branch)
        generated2 = inventory_json(probed=7, marker="denied-close").encode("utf-8")
        self.inventory.write_bytes(generated2)
        new_branch = self.candidate_branch(generated2)
        fake.denied.add("pr:close")
        fake.calls.clear()

        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("gh pr close failed", stderr)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertIn("gh pr close failed", str(receipt["publication"]["error"]))
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertNotIn("close_comment", fake.prs[0])
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertIsNone(fake.remote_branch_sha(new_branch))
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)

    def test_negative_multiple_open_automation_prs_fail_closed(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated)
        duplicate = dict(fake.prs[0])
        duplicate.update({
            "number": 2,
            "url": f"https://github.com/{REPO}/pull/2",
            "branch": MODULE.candidate_branch(BRANCH, "0" * 40, hashlib.sha256(generated).hexdigest()),
            "headRefOid": None,
        })
        fake.prs.append(duplicate)
        fake.next_pr = 3
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("ambiguous_multiple_open_automation_prs", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual([pr["state"] for pr in fake.prs], ["open", "open"])
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))
        self.assertFalse(any(call[0][:2] == ["pr", "create"] for call in fake.calls))

    def test_automation_branch_with_wrong_title_fails_closed_without_closing(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated)
        old_sha = self.remote_branch_sha(old_branch)
        fake.prs[0]["title"] = "Manually retitled automation PR"
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("automation_pr_title_mismatch", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertNotIn("close_comment", fake.prs[0])
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_unrelated_open_pr_is_not_closed_during_changed_publication(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        unrelated = {
            "number": 7,
            "url": f"https://github.com/{REPO}/pull/7",
            "title": "Unrelated open change",
            "body": "Closes #70\n",
            "branch": "feature/unrelated",
            "state": "open",
            "headRefOid": "7" * 40,
            "baseRefName": "main",
            "isCrossRepository": False,
            "headRepository": REPO,
            "author": {"is_bot": False, "login": "unrelated-user"},
            "files": [{"path": "README.md"}],
        }
        fake.prs.append(unrelated)
        fake.next_pr = 8
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "changed"', stdout)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "created_pr")
        self.assertEqual(receipt["publication"]["pr_number"], 8)
        self.assertEqual(len(fake.prs), 2)
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertNotIn("close_comment", fake.prs[0])
        self.assertEqual(fake.prs[0]["body"], "Closes #70\n")
        self.assertEqual(fake.prs[1]["state"], "open")
        self.assertEqual(fake.prs[1]["branch"], self.candidate_branch(generated))
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_automation_author_requires_known_bot_shape_or_positive_bot_signal(self) -> None:
        accepted = (
            ("app/github-actions", {"is_bot": True, "login": "app/github-actions"}),
            ("github-actions[bot]", {"login": "github-actions[bot]"}),
            ("github-actions[bot]", {"is_bot": True, "login": "github-actions[bot]"}),
            ("github-actions", {"is_bot": True, "login": "github-actions"}),
        )
        for expected, value in accepted:
            with self.subTest(value=value):
                self.assertEqual(MODULE.author_login(value), expected)
        rejected = (
            None,
            {},
            {"login": None},
            {"login": "attacker"},
            {"login": "github-actions"},
            {"is_bot": False, "login": "github-actions"},
            {"is_bot": False, "login": "app/github-actions"},
            {"is_bot": "true", "login": "github-actions"},
            {"login": "github-actions[bot]x"},
            {"login": "github-actions-spoof"},
            {"login": "github-actions[bot]/../attacker"},
        )
        for value in rejected:
            with self.subTest(value=value):
                self.assertIsNone(MODULE.author_login(value))

    def test_spoofed_same_title_tracking_issue_unrelated_author_fails_closed(self) -> None:
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        fake = FakeGitHub(remote=self.remote)
        fake.prs.clear()
        fake.issues.append({
            "number": 777,
            "title": MODULE.ISSUE_TITLE,
            "url": f"https://github.com/{REPO}/issues/777",
            "author": {"is_bot": False, "login": "unrelated-author"},
            "body": "Unrelated discussion",
            "state": "OPEN",
        })
        fake.next_issue = 778

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("tracking_issue_author_mismatch", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(len(fake.issues), 1)
        self.assertEqual(fake.issues[0]["number"], 777)
        self.assertEqual(fake.issues[0]["body"], "Unrelated discussion")
        self.assertEqual(fake.issues[0]["state"], "OPEN")
        self.assertEqual(fake.prs, [])
        self.assertFalse(any(call[0][:2] == ["issue", "create"] for call in fake.calls))
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_tracking_issue_without_automation_marker_fails_closed(self) -> None:
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        fake = FakeGitHub(remote=self.remote)
        fake.issues.append({
            "number": 777,
            "title": MODULE.ISSUE_TITLE,
            "url": f"https://github.com/{REPO}/issues/777",
            "author": {"is_bot": True, "login": "app/github-actions"},
            "body": "Unrelated discussion",
            "state": "OPEN",
        })
        fake.next_issue = 778

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("tracking_issue_marker_missing_or_ambiguous", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(len(fake.issues), 1)
        self.assertEqual(fake.issues[0]["body"], "Unrelated discussion")
        self.assertEqual(fake.prs, [])
        self.assertFalse(any(call[0][:2] == ["issue", "create"] for call in fake.calls))

    def test_spoofed_pr_author_fails_closed_without_closing(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated)
        old_sha = self.remote_branch_sha(old_branch)
        fake.prs[0]["author"] = {"login": "unrelated-author"}
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("pr_author_mismatch", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertNotIn("close_comment", fake.prs[0])
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))
        self.assertFalse(any(call[0][:2] == ["pr", "create"] for call in fake.calls))

    def test_open_pr_scan_full_page_fails_closed_on_no_change_revert(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated)
        old_sha = self.remote_branch_sha(old_branch)
        for index in range(MODULE.OPEN_PR_SCAN_LIMIT - 1):
            number = 1000 + index
            fake.prs.append({
                "number": number,
                "url": f"https://github.com/{REPO}/pull/{number}",
                "title": f"Unrelated open change {index}",
                "body": "",
                "branch": f"feature/unrelated-{index}",
                "state": "open",
                "headRefOid": "a" * 40,
                "baseRefName": "main",
                "isCrossRepository": False,
                "headRepository": REPO,
                "author": {"is_bot": False, "login": "unrelated-author"},
                "files": [{"path": "README.md"}],
            })
        self.assertEqual(len(fake.prs), MODULE.OPEN_PR_SCAN_LIMIT)
        self.inventory.write_bytes(self.baseline_bytes)
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("open_pr_scan_full_page", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["change"]["status"], "no_change")
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertFalse(any(call[0][:2] == ["pr", "close"] for call in fake.calls))

    def test_reuse_stripped_tracking_issue_fails_closed_without_duplicate(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        candidate = self.candidate_branch(generated)
        remote_sha = self.remote_branch_sha(candidate)
        fake.issues[0]["body"] = MODULE.ISSUE_MARKER
        fake.issues[0]["labels"] = []
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("tracking_issue_type_label_invalid", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(len(fake.issues), 1)
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertEqual(self.remote_branch_sha(candidate), remote_sha)
        self.assertFalse(any(call[0][:2] == ["issue", "create"] for call in fake.calls))
        self.assertFalse(any(call[0][:2] == ["pr", "edit"] for call in fake.calls))

    def test_reuse_tracking_issue_without_gira_sections_fails_closed(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        fake.issues[0]["body"] = MODULE.ISSUE_MARKER
        fake.issues[0]["labels"] = ["type:task", "status:ready"]
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("tracking_issue_gira_section_missing", stderr)
        self.assertEqual(stdout, "")
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(len(fake.issues), 1)
        self.assertFalse(any(call[0][:2] == ["issue", "create"] for call in fake.calls))
        self.assertFalse(any(call[0][:2] == ["pr", "edit"] for call in fake.calls))

    def test_reuse_tracking_issue_with_invalid_lifecycle_label_fails_closed(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        self.create_open_pr_via_first_run(fake)
        fake.issues[0]["labels"] = ["type:task", "status:blocked"]
        fake.calls.clear()

        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("tracking_issue_lifecycle_label_invalid", stderr)
        self.assertEqual(self.read_receipt()["publication"]["action"], "failed")
        self.assertEqual(fake.prs[0]["state"], "open")
        self.assertFalse(any(call[0][:2] == ["issue", "create"] for call in fake.calls))

    def test_tracking_issue_lifecycle_block_is_validated(self) -> None:
        base_issue = {
            "labels": [{"name": "type:task"}, {"name": "status:ready"}],
            "body": gira_ready_issue_body(),
        }
        MODULE.verify_tracking_issue_gira(base_issue)
        with_lifecycle = dict(base_issue)
        with_lifecycle["body"] = base_issue["body"] + (
            "\n<!-- gira:lifecycle:start -->\n"
            "base_branch: main\n"
            "branch_policy_mode: github-flow\n"
            "<!-- gira:lifecycle:end -->\n"
        )
        MODULE.verify_tracking_issue_gira(with_lifecycle)
        duplicated = dict(with_lifecycle)
        duplicated["body"] = with_lifecycle["body"] + "\n" + with_lifecycle["body"][with_lifecycle["body"].index(MODULE.GIRA_LIFECYCLE_START):]
        with self.assertRaises(MODULE.PublishError) as caught:
            MODULE.verify_tracking_issue_gira(duplicated)
        self.assertIn("tracking_issue_lifecycle_block_malformed", str(caught.exception))
        missing_base = dict(with_lifecycle)
        missing_base["body"] = base_issue["body"] + (
            "\n<!-- gira:lifecycle:start -->\n<!-- gira:lifecycle:end -->\n"
        )
        with self.assertRaises(MODULE.PublishError) as caught:
            MODULE.verify_tracking_issue_gira(missing_base)
        self.assertIn("tracking_issue_lifecycle_block_malformed", str(caught.exception))

    def test_no_change_supersedes_verified_pr_even_when_issue_gira_fields_degraded(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        old_branch = self.candidate_branch(generated)
        old_sha = self.remote_branch_sha(old_branch)
        fake.issues[0]["body"] = MODULE.ISSUE_MARKER
        fake.issues[0]["labels"] = []
        self.inventory.write_bytes(self.baseline_bytes)
        fake.calls.clear()

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"action": "superseded_pr"', stdout)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "superseded_pr")
        self.assertTrue(receipt["publication"]["review_invalidated"])
        self.assertEqual(fake.prs[0]["state"], "closed")
        self.assertEqual(self.remote_branch_sha(old_branch), old_sha)
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)
        self.assertEqual(len(fake.issues), 1)

    def test_default_observation_artifact_name_includes_run_attempt(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)

        code, stdout, stderr = self.invoke(
            fake,
            run_id="801001",
            run_attempt="2",
            artifact_name=None,
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "changed"', stdout)
        receipt = self.read_receipt()
        self.assertEqual(receipt["run_attempt"], "2")
        artifact = "health-coverage-inventory-observation-801001-2"
        body = str(fake.prs[0]["body"])
        self.assertEqual(body.count(artifact), 2)
        self.assertIn("Observation run: `801001` attempt `2`", body)

    def test_validation_failure_writes_sanitized_failure_receipt_without_publishing(self) -> None:
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        fake = FakeGitHub(remote=self.remote)
        code, stdout, stderr = self.invoke(
            fake,
            validation_status="failed",
            validation_exit_code="2",
            validation_results=[
                "url_ratchet_exit_code=2",
                "generate_write_exit_code=125",
                "generate_check_exit_code=125",
            ],
        )
        self.assertEqual(code, 1)
        self.assertIn("validation_failed (exit 2)", stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(fake.calls, [])
        receipt = self.read_receipt()
        self.assertEqual(receipt["change"]["status"], "validation_failed")
        self.assertEqual(receipt["validation"]["status"], "failed")
        self.assertEqual(receipt["validation"]["exit_code"], 2)
        self.assertEqual(receipt["validation"]["results"][0], "url_ratchet_exit_code=2")
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(receipt["publication"]["error"], "validation_failed (exit 2)")
        self.assertEqual(receipt["inventory"]["sha256"], hashlib.sha256(generated).hexdigest())
        self.assertFalse(self.diff.exists())
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)
        self.assertNotIn(BRANCH, self.git(self.remote, "for-each-ref", "--format=%(refname)"))

    def test_missing_evidence_fails_closed_and_writes_failure_receipt(self) -> None:
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        cases = [
            ("missing_validation_evidence", {"validation_checks": []}),
            ("missing_baseline_inventory", {"baseline": str(self.staging / "missing-baseline.json")}),
        ]
        for expected, overrides in cases:
            with self.subTest(expected=expected):
                self.baseline.write_bytes(self.baseline_bytes)
                fake = FakeGitHub(remote=self.remote)
                code, _, stderr = self.invoke(fake, **overrides)
                self.assertEqual(code, 1)
                self.assertIn(expected, stderr)
                receipt = self.read_receipt()
                self.assertEqual(receipt["publication"]["action"], "failed")
                self.assertIn(expected, str(receipt["publication"]["error"]))
                self.assertEqual(fake.calls, [])
        self.baseline.write_bytes(self.baseline_bytes)
        self.inventory.unlink()
        fake = FakeGitHub(remote=self.remote)
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("missing_generated_inventory", stderr)
        self.assertEqual(self.read_receipt()["publication"]["action"], "failed")

    def test_failure_receipt_and_logs_do_not_leak_secrets_or_raw_stderr(self) -> None:
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        fake = FakeGitHub(remote=self.remote, denied={"pr:create"})
        fake.secret_denied = {"pr:create"}
        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("gh pr create failed", stderr)
        receipt_text = self.receipt.read_text(encoding="utf-8")
        for secret in ("supersecret", "ghp_SECRETTOKEN", "abc123", "x-access-token"):
            self.assertNotIn(secret, stderr)
            self.assertNotIn(secret, receipt_text)
            self.assertNotIn(secret, stdout)

        completed = subprocess.CompletedProcess(
            ["gh", "pr", "create"],
            1,
            stdout="",
            stderr="fatal: https://x-access-token:ghp_SECRETTOKEN@github.com token=supersecret",
        )
        with mock.patch.object(MODULE.subprocess, "run", return_value=completed):
            with self.assertRaises(MODULE.PublishError) as caught:
                MODULE.gh(["pr", "create", "--repo", REPO])
        error_text = str(caught.exception)
        self.assertIn("exit 1", error_text)
        for secret in ("supersecret", "ghp_SECRETTOKEN", "x-access-token"):
            self.assertNotIn(secret, error_text)

        sanitized = MODULE.sanitize_error(
            "Authorization: Bearer abc123 token=supersecret "
            "https://x-access-token:ghp_SECRETTOKEN@github.com"
        )
        for secret in ("supersecret", "ghp_SECRETTOKEN", "abc123"):
            self.assertNotIn(secret, sanitized)

    def _run_regenerate_shell(
        self,
        *,
        validate_rc: int = 0,
        write_rc: int = 0,
        check_rc: int = 0,
        registry_time: str = "2026-12-24T00:00:00+09:00",
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, str], list[str]]:
        workflow = yaml.safe_load(
            (ROOT / ".github" / "workflows" / "health-coverage-inventory-refresh.yml").read_text(encoding="utf-8")
        )
        regenerate = next(
            step for step in workflow["jobs"]["refresh-inventory"]["steps"] if step.get("id") == "regenerate"
        )
        with tempfile.TemporaryDirectory() as tmp:
            shell_root = pathlib.Path(tmp)
            stub_dir = shell_root / "stubs"
            stub_dir.mkdir()
            for name, value in (("validate", validate_rc), ("write", write_rc), ("check", check_rc)):
                (stub_dir / f"{name}.rc").write_text(str(value), encoding="utf-8")
            stub_log = shell_root / "calls.log"
            stub_log.write_text("", encoding="utf-8")
            python_stub = shell_root / ".venv" / "bin" / "python"
            python_stub.parent.mkdir(parents=True)
            python_stub.write_text(
                "#!/bin/bash\n"
                "mode=\"\"\n"
                "target=\"\"\n"
                "for arg in \"$@\"; do\n"
                "  case \"$arg\" in\n"
                "    *validate-registry-endpoint-urls.py) mode=\"validate\" ;;\n"
                "    *generate-health-coverage-inventory.py) mode=\"generate\" ;;\n"
                "    --write) target=\"write\" ;;\n"
                "    --check) target=\"check\" ;;\n"
                "  esac\n"
                "done\n"
                "printf '%s\\n' \"$*\" >> \"${STUB_LOG}\"\n"
                "key=\"${mode}\"\n"
                "if [ \"${mode}\" = \"generate\" ]; then key=\"${target}\"; fi\n"
                "if [ -z \"${key}\" ]; then echo \"unexpected python invocation: $*\" >&2; exit 99; fi\n"
                "rc=\"$(cat \"${STUB_DIR}/${key}.rc\")\"\n"
                "exit \"${rc}\"\n",
                encoding="utf-8",
            )
            python_stub.chmod(0o755)
            github_output = shell_root / "github-output.txt"
            github_output.write_text("", encoding="utf-8")
            wrapper = shell_root / "run.sh"
            wrapper.write_text(
                "set -eo pipefail\n"
                "git() {\n"
                "  printf 'git %s\\n' \"$*\" >> \"${STUB_LOG}\"\n"
                "  if [ \"${1:-}\" = \"log\" ]; then\n"
                "    printf '%s' \"${STUB_REGISTRY_TIME:-}\"\n"
                "  fi\n"
                "  return 0\n"
                "}\n"
                f"{regenerate['run']}\n",
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "STUB_DIR": str(stub_dir),
                "STUB_LOG": str(stub_log),
                "STUB_REGISTRY_TIME": registry_time,
                "GITHUB_OUTPUT": str(github_output),
            }
            result = subprocess.run(
                ["bash", "-e", str(wrapper)],
                cwd=shell_root,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            outputs: dict[str, str] = {}
            for line in github_output.read_text(encoding="utf-8").splitlines():
                key, separator, value = line.partition("=")
                if separator:
                    outputs[key] = value
            calls = stub_log.read_text(encoding="utf-8").splitlines()
            return result, outputs, calls

    def test_regenerate_run_block_succeeds_under_inherited_errexit(self) -> None:
        result, outputs, calls = self._run_regenerate_shell()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outputs["validation_status"], "passed")
        self.assertEqual(outputs["validation_exit_code"], "0")
        self.assertEqual(outputs["registry_recorded_at"], "2026-12-24T00:00:00+09:00")
        self.assertEqual(outputs["url_ratchet_exit_code"], "0")
        self.assertEqual(outputs["generate_write_exit_code"], "0")
        self.assertEqual(outputs["generate_check_exit_code"], "0")
        self.assertTrue(any("validate-registry-endpoint-urls.py" in call for call in calls))
        self.assertTrue(any("generate-health-coverage-inventory.py" in call and "--write" in call for call in calls))
        self.assertTrue(any("generate-health-coverage-inventory.py" in call and "--check" in call for call in calls))
        self.assertTrue(any(call.startswith("git checkout -- data/data-go-kr.registry.json") for call in calls))

    def test_regenerate_run_block_records_each_failure_and_skipped_check(self) -> None:
        cases = [
            ("url_failure", 1, 0, 0, "1", "1", "125", "125", False, False),
            ("write_failure", 0, 4, 0, "4", "0", "4", "125", True, False),
            ("check_failure", 0, 0, 6, "6", "0", "0", "6", True, True),
        ]
        for name, url_rc, write_rc, check_rc, expected_exit, expected_url, expected_write, expected_check, has_write, has_check in cases:
            with self.subTest(name=name):
                result, outputs, calls = self._run_regenerate_shell(
                    validate_rc=url_rc,
                    write_rc=write_rc,
                    check_rc=check_rc,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(outputs["validation_status"], "failed")
                self.assertEqual(outputs["validation_exit_code"], expected_exit)
                self.assertEqual(outputs["url_ratchet_exit_code"], expected_url)
                self.assertEqual(outputs["generate_write_exit_code"], expected_write)
                self.assertEqual(outputs["generate_check_exit_code"], expected_check)
                self.assertTrue(any(call.startswith("git checkout -- data/data-go-kr.registry.json") for call in calls))
                self.assertEqual(
                    any("generate-health-coverage-inventory.py" in call and "--write" in call for call in calls),
                    has_write,
                )
                self.assertEqual(
                    any("generate-health-coverage-inventory.py" in call and "--check" in call for call in calls),
                    has_check,
                )

    def test_regenerate_run_block_fails_when_registry_timestamp_is_missing(self) -> None:
        result, outputs, calls = self._run_regenerate_shell(registry_time="")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(outputs["validation_status"], "failed")
        self.assertEqual(outputs["validation_exit_code"], "1")
        self.assertEqual(outputs["registry_recorded_at"], "")
        self.assertEqual(outputs["url_ratchet_exit_code"], "0")
        self.assertEqual(outputs["generate_write_exit_code"], "125")
        self.assertEqual(outputs["generate_check_exit_code"], "125")
        self.assertFalse(any("generate-health-coverage-inventory.py" in call for call in calls))
        self.assertTrue(any(call.startswith("git checkout -- data/data-go-kr.registry.json") for call in calls))

    def test_workflow_contract_uses_non_hidden_staging_and_separate_artifacts(self) -> None:
        workflow_path = ROOT / ".github" / "workflows" / "health-coverage-inventory-refresh.yml"
        text = workflow_path.read_text(encoding="utf-8")
        document = yaml.safe_load(text)
        self.assertIsInstance(document, dict)
        self.assertIn("schedule", document[True])
        self.assertEqual(document[True]["schedule"][0]["cron"], "05 22 * * *")
        self.assertIn("github.ref == 'refs/heads/main'", text)
        self.assertNotIn(".datapan", text)
        self.assertIn("${{ runner.temp }}/health-coverage-inventory-observation", text)
        self.assertIn("actions/setup-python@v6", text)
        self.assertIn("astral-sh/setup-uv@v7", text)
        self.assertIn("uv venv --python 3.12 .venv", text)
        self.assertIn("uv pip install --python .venv/bin/python jsonschema", text)
        self.assertIn(".venv/bin/python", text)
        self.assertNotIn("python3", text)
        job = document["jobs"]["refresh-inventory"]
        job_env = job.get("env") or {}
        self.assertNotIn("OBSERVATION_DIR", job_env)
        self.assertFalse(any("runner.temp" in str(value) for value in job_env.values()))
        steps_by_id = {step.get("id"): step for step in job["steps"] if step.get("id")}
        setup_venv_lines = [line.strip() for line in steps_by_id["setup_venv"]["run"].splitlines() if line.strip()]
        self.assertEqual(
            setup_venv_lines,
            ["uv venv --python 3.12 .venv", "uv pip install --python .venv/bin/python jsonschema"],
        )
        step_ids = [step.get("id") for step in job["steps"] if step.get("id")]
        self.assertLess(step_ids.index("setup_venv"), step_ids.index("regenerate"))
        self.assertEqual(steps_by_id["regenerate"]["run"].lstrip().splitlines()[0], "set +e")
        self.assertIn("OBSERVATION_DIR", steps_by_id["prepare"]["env"])
        self.assertIn("runner.temp", steps_by_id["prepare"]["env"]["OBSERVATION_DIR"])
        publisher = next(
            step for step in job["steps"]
            if step.get("name") == "Record observation receipt and route changes through reviewed PR"
        )
        self.assertEqual(
            publisher["if"],
            "always() && steps.checkout.outcome == 'success' && steps.setup_venv.outcome == 'success'",
        )
        self.assertIn("OBSERVATION_DIR", publisher["env"])
        self.assertIn("runner.temp", publisher["env"]["OBSERVATION_DIR"])
        summary = next(step for step in job["steps"] if step.get("name") == "Write step summary")
        self.assertIn("OBSERVATION_DIR", summary["env"])
        self.assertIn("runner.temp", summary["env"]["OBSERVATION_DIR"])
        self.assertNotIn("git push origin main", text)
        self.assertNotIn("gh pr merge", text)
        self.assertNotIn("--force", text)
        self.assertNotIn("force-with-lease", text)
        self.assertNotIn("checkout -B", text)
        self.assertIn("pull-requests: write", text)
        self.assertIn("issues: write", text)
        self.assertIn("contents: write", text)
        self.assertIn("--validation-status", text)
        self.assertIn("--validation-exit-code", text)
        self.assertIn("--validation-result", text)
        self.assertIn("--assert-gates", text)
        self.assertIn("validate-registry-endpoint-urls.py", text)
        self.assertIn("git checkout -- data/data-go-kr.registry.json", text)
        self.assertIn("path: data/health-coverage-inventory.json", text)
        self.assertIn("if: always() && steps.regenerate.outputs.validation_status == 'passed'", text)
        self.assertIn(
            "name: health-coverage-inventory-observation-${{ github.run_id }}-${{ github.run_attempt }}",
            text,
        )
        self.assertIn(
            '--artifact-name "health-coverage-inventory-observation-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"',
            text,
        )
        self.assertIn("path: ${{ runner.temp }}/health-coverage-inventory-observation/", text)
        self.assertIn("retention-days: 90", text)
        self.assertIn("if-no-files-found: error", text)

        script_text = SCRIPT_PATH.read_text(encoding="utf-8")
        for forbidden in ("--force", "force-with-lease", "checkout -B", "reset --hard", "push origin main"):
            self.assertNotIn(forbidden, script_text)

        docs = (ROOT / "docs" / "health-coverage-inventory-refresh.md").read_text(encoding="utf-8")
        self.assertIn("gh workflow run verify-release.yml", docs)
        self.assertIn("--ref <verified same-repo candidate branch>", docs)
        self.assertIn("-f expected_head_sha=<exact head>", docs)
        self.assertIn("can_approve_pull_request_reviews=true", docs)
        self.assertIn("independent review", docs)
        self.assertIn("mandatory", docs)
        self.assertIn("scripts/local-reviewer.py verify-merge", docs)
        self.assertIn("--head-sha <exact-reviewed-head-sha>", docs)
        self.assertIn("--evidence <independent-review-evidence.json>", docs)
        self.assertIn("Native GitHub approval alone is not sufficient", docs)
        self.assertIn("gira ticket review <issue-number>", docs)
        self.assertIn("gira ticket finish <issue-number> --repo StatPan/datapan-registry --expect-head <exact-reviewed-head-sha> --dry-run", docs)
        self.assertIn("gira ticket finish <issue-number> --repo StatPan/datapan-registry --expect-head <exact-reviewed-head-sha> --apply", docs)
        self.assertIn("candidate branch is immutable", docs)
        self.assertIn("superseded_pr", docs)
        self.assertIn("current-`main` mismatch", docs)
        self.assertIn("Reused PR artifact refresh", docs)
        self.assertIn("type:task", docs)
        self.assertIn("status:ready", docs)
        self.assertIn("request_review", docs)
        self.assertIn("health-coverage-inventory-observation-<run_id>-<run_attempt>", docs)

        verify_fast = (ROOT / "scripts" / "verify-fast.py").read_text(encoding="utf-8")
        self.assertIn('"tests/test_health_coverage_inventory_refresh.py",', verify_fast)


if __name__ == "__main__":
    unittest.main()
