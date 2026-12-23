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
            branch = args[args.index("--head") + 1]
            rows = [self._pr_row(pr) for pr in self.prs if pr.get("state", "open") == "open" and pr["branch"] == branch]
            return json.dumps(rows)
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
            number = self.next_issue
            self.next_issue += 1
            url = f"https://github.com/{REPO}/issues/{number}"
            self.issues.append({
                "number": number,
                "title": title,
                "url": url,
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
            "artifact_name": f"health-coverage-inventory-observation-{RUN_ID}",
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
            "--artifact-name", str(values["artifact_name"]),
        ]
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

    def remote_branch_sha(self, branch: str = BRANCH) -> str:
        return self.git(self.remote, "rev-parse", f"refs/heads/{branch}").strip()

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
        self.assertEqual(publication["branch"], BRANCH)
        self.assertEqual(publication["pr_number"], 1)
        self.assertEqual(publication["issue_number"], 1)
        self.assertRegex(str(publication["commit_sha"]), r"^[0-9a-f]{40}$")

        self.assertEqual(self.remote_file(f"refs/heads/{BRANCH}", INVENTORY_REL), generated)
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(len(fake.issues), 1)
        pr_body = str(fake.prs[0]["body"])
        commit_sha = str(publication["commit_sha"])
        self.assertIn(MODULE.PR_MARKER_TEMPLATE.format(digest=hashlib.sha256(generated).hexdigest()), pr_body)
        self.assertIn("Closes #1", pr_body)
        self.assertIn("gira ticket review 1", pr_body)
        self.assertIn("gira ticket finish 1", pr_body)
        self.assertIn("Independent receipt is mandatory".lower(), pr_body.lower())
        self.assertIn("GITHUB_TOKEN", pr_body)
        self.assertIn("Do not add or substitute credentials", pr_body)
        self.assertIn("auto-merge", pr_body)
        self.assertIn(
            f"gh workflow run verify-release.yml --ref {BRANCH} -f expected_head_sha={commit_sha}",
            pr_body,
        )
        issue_body = str(fake.issues[0]["body"])
        self.assertIn(hashlib.sha256(generated).hexdigest(), issue_body)
        self.assertIn("independent Gira review", issue_body)

    def test_unchanged_path_retains_receipt_without_github_or_branch(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "no_change"', stdout)
        self.assertEqual(fake.calls, [])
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

    def test_duplicate_path_reuses_verified_open_pr_without_new_commit_issue_or_pr(self) -> None:
        _, generated = self.create_open_pr_via_first_run(FakeGitHub(remote=self.remote))
        fake = FakeGitHub(remote=self.remote)
        # Rebuild the same verified fake state from the remote branch.
        first_receipt = self.read_receipt()
        fake.prs.append({
            "number": 1,
            "url": f"https://github.com/{REPO}/pull/1",
            "title": MODULE.PR_TITLE,
            "body": f"{MODULE.PR_MARKER_TEMPLATE.format(digest=hashlib.sha256(generated).hexdigest())}\n\nCloses #1\n",
            "branch": BRANCH,
            "state": "open",
            "headRefOid": None,
            "baseRefName": "main",
            "isCrossRepository": False,
            "headRepository": REPO,
            "files": [{"path": INVENTORY_REL}],
        })
        fake.issues.append({
            "number": 1,
            "title": MODULE.ISSUE_TITLE,
            "url": f"https://github.com/{REPO}/issues/1",
            "body": "tracking",
            "state": "OPEN",
        })
        fake.next_pr = 2
        fake.next_issue = 2
        remote_sha = self.remote_branch_sha()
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
        self.assertEqual(self.remote_branch_sha(), remote_sha)
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(fake.calls[0][0][:2], ["pr", "list"])
        self.assertEqual(fake.calls[1][0][:2], ["issue", "view"])

    def test_pr_body_marker_is_not_trusted_when_remote_head_bytes_differ(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated1 = self.create_open_pr_via_first_run(fake)
        first_sha = self.remote_branch_sha()
        first_receipt = self.read_receipt()
        self.assertEqual(first_receipt["publication"]["commit_sha"], first_sha)
        generated2 = inventory_json(probed=3, marker="newer").encode("utf-8")
        self.inventory.write_bytes(generated2)
        # A marker alone must not make the publisher reuse the stale candidate.
        fake.prs[0]["body"] = (
            f"{MODULE.PR_MARKER_TEMPLATE.format(digest=hashlib.sha256(generated2).hexdigest())}\n\nCloses #1\n"
        )

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"action": "reused_pr_updated"', stdout)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "reused_pr_updated")
        new_sha = self.remote_branch_sha()
        self.assertNotEqual(new_sha, first_sha)
        self.assertEqual(self.git(self.remote, "rev-parse", f"{new_sha}^").strip(), first_sha)
        self.assertEqual(self.remote_file(f"refs/heads/{BRANCH}", INVENTORY_REL), generated2)
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(len(fake.issues), 1)
        self.assertIn(MODULE.PR_MARKER_TEMPLATE.format(digest=hashlib.sha256(generated2).hexdigest()), str(fake.prs[0]["body"]))
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD").strip(), self.main_sha)

    def test_stale_pr_body_is_recovered_for_same_remote_candidate_without_new_commit(self) -> None:
        fake = FakeGitHub(remote=self.remote)
        _, generated = self.create_open_pr_via_first_run(fake)
        remote_sha = self.remote_branch_sha()
        fake.prs[0]["body"] = "Closes #1\n"

        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"action": "reused_pr_updated"', stdout)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "reused_pr_updated")
        self.assertEqual(receipt["publication"]["commit_sha"], remote_sha)
        self.assertEqual(self.remote_branch_sha(), remote_sha)
        self.assertIn(MODULE.PR_MARKER_TEMPLATE.format(digest=hashlib.sha256(generated).hexdigest()), str(fake.prs[0]["body"]))
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(len(fake.issues), 1)

    def test_partial_branch_push_recovers_idempotently_after_denied_issue_creation(self) -> None:
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        fake = FakeGitHub(remote=self.remote, denied={"issue:create"})
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("gh issue create failed", stderr)
        failed_receipt = self.read_receipt()
        self.assertEqual(failed_receipt["publication"]["action"], "failed")
        self.assertIn("gh issue create failed", str(failed_receipt["publication"]["error"]))
        first_remote_sha = self.remote_branch_sha()
        self.assertEqual(self.remote_file(f"refs/heads/{BRANCH}", INVENTORY_REL), generated)
        self.assertEqual(fake.prs, [])
        self.assertEqual(fake.issues, [])

        fake.denied.clear()
        code, stdout, stderr = self.invoke(fake)
        self.assertEqual(code, 0, stderr)
        self.assertIn('"status": "changed"', stdout)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "created_pr")
        self.assertEqual(receipt["publication"]["commit_sha"], first_remote_sha)
        self.assertEqual(self.remote_branch_sha(), first_remote_sha)
        self.assertEqual(len(fake.prs), 1)
        self.assertEqual(len(fake.issues), 1)
        self.assertIn("Closes #1", str(fake.prs[0]["body"]))

    def test_partial_branch_and_issue_recover_idempotently_after_denied_pr_creation(self) -> None:
        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        fake = FakeGitHub(remote=self.remote, denied={"pr:create"})
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("gh pr create failed", stderr)
        first_remote_sha = self.remote_branch_sha()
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
        self.assertEqual(self.remote_branch_sha(), first_remote_sha)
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
        clone = self.workspace / "clone"
        self.git(self.workspace, "clone", "-q", str(self.remote), str(clone))
        self.git(clone, "checkout", "-q", "main")
        self.git(clone, "checkout", "-q", "-b", BRANCH)
        (clone / "README.md").write_text("unrelated work\n", encoding="utf-8")
        self.git(clone, "add", "README.md")
        self.git(
            clone,
            "-c", "user.name=Test",
            "-c", "user.email=test@example.invalid",
            "commit", "-q", "-m", "unrelated work",
        )
        self.git(clone, "push", "-q", "origin", BRANCH)
        unrelated_sha = self.remote_branch_sha()

        generated = inventory_json(probed=2).encode("utf-8")
        self.inventory.write_bytes(generated)
        fake = FakeGitHub(remote=self.remote)
        code, _, stderr = self.invoke(fake)
        self.assertEqual(code, 1)
        self.assertIn("remote_branch_changed_files_mismatch", stderr)
        receipt = self.read_receipt()
        self.assertEqual(receipt["publication"]["action"], "failed")
        self.assertEqual(self.remote_branch_sha(), unrelated_sha)
        self.assertEqual(self.remote_branch_sha("main"), self.main_sha)
        self.assertEqual(fake.prs, [])
        self.assertEqual(fake.issues, [])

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
        self.assertIn(".venv/bin/python", text)
        self.assertNotIn("python3", text)
        job = document["jobs"]["refresh-inventory"]
        job_env = job.get("env") or {}
        self.assertNotIn("OBSERVATION_DIR", job_env)
        self.assertFalse(any("runner.temp" in str(value) for value in job_env.values()))
        steps_by_id = {step.get("id"): step for step in job["steps"] if step.get("id")}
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
        self.assertIn("name: health-coverage-inventory-observation-${{ github.run_id }}", text)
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

        verify_fast = (ROOT / "scripts" / "verify-fast.py").read_text(encoding="utf-8")
        self.assertIn('"tests/test_health_coverage_inventory_refresh.py",', verify_fast)


if __name__ == "__main__":
    unittest.main()
