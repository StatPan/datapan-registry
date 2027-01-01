from contextlib import contextmanager
from io import BytesIO, StringIO
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import promote_runtime_freshness_import as promotion
import catalogue_verified_promotion as verified
from runtime_freshness_import_proof import path_for, proof_for


REPOSITORY = verified.REPOSITORY
REAL_SUBPROCESS = subprocess
RUN_ID = "123"
ARTIFACT_SHA = "c" * 64


class SubprocessProxy:
    """Expose a fake run() to the promoter while leaving check_output real."""

    def __init__(self, run):
        self._run = run

    def __getattr__(self, name):
        return getattr(REAL_SUBPROCESS, name)

    def run(self, *args, **kwargs):
        return self._run(*args, **kwargs)


def write_candidate_files(root, base, revision, run_id, attempt, artifact_sha256):
    receipt = {
        "schema_version": "datapan.runtime-freshness-import-receipt.v1",
        "generated_at": "2026-10-01T12:00:00Z",
        "run_id": str(run_id),
        "source_id": "data_go_kr",
        "inputs": {"sanitized_report_sha256": "a" * 64, "run_receipt_sha256": "b" * 64},
        "summary": {"reported_results": 1, "observations_projected": 1},
        "results": [],
    }
    receipt_bytes = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode()
    receipt_path = f"reports/runtime-freshness-imports/{run_id}.json"
    admission = {
        "schema_version": "datapan.runtime-freshness-import-admission.v1",
        "admitted_at": "2026-10-01T12:00:00Z",
        "run_id": str(run_id),
        "producer": {
            "repository": REPOSITORY,
            "revision": revision,
            "run_id": str(run_id),
            "run_url": f"https://github.com/{REPOSITORY}/actions/runs/{run_id}",
        },
        "inputs": {
            "sanitized_report_sha256": "a" * 64,
            "run_receipt_sha256": "b" * 64,
            "import_receipt": {
                "path": receipt_path,
                "sha256": hashlib.sha256(receipt_bytes).hexdigest(),
            },
            "planned_identity_set": {"count": 1, "sha256": "d" * 64},
        },
        "outcome": "imported",
        "arithmetic": {
            "before": {"total": 0, "verified": 0, "failed": 0, "skipped": 0, "unknown": 0},
            "selected": {"total": 1, "verified": 1, "failed": 0, "skipped": 0, "unknown": 0},
            "after": {"total": 1, "verified": 1, "failed": 0, "skipped": 0, "unknown": 0},
            "selected_new_results": 1,
        },
        "selected_identity_set": {"count": 1, "sha256": "e" * 64},
    }
    admission_bytes = (json.dumps(admission, indent=2, sort_keys=True) + "\n").encode()
    proof = proof_for(
        admission_bytes, receipt_bytes, base_sha=base,
        artifact_sha256=artifact_sha256, run_attempt=attempt,
    )
    files = {
        Path(f"reports/runtime-freshness-import-admissions/{run_id}.json"): admission_bytes,
        Path(receipt_path): receipt_bytes,
        path_for(str(run_id)): (json.dumps(proof, indent=2, sort_keys=True) + "\n").encode(),
        Path("reports/latest-verification.json"): json.dumps({"run_id": str(run_id)}).encode() + b"\n",
    }
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return receipt_bytes, admission_bytes


class FakeGitHub:
    def __init__(self, main_sha):
        self.main_sha = main_sha
        self.issues = []
        self.pulls = []
        self.verify_runs = []
        self.run_jobs = {}
        self.dispatch_calls = []
        self.calls = []
        self.failures = {}
        self.after_pull_create = None
        self.next_issue = 1
        self.next_pr = 1
        self.next_run = 1000

    @staticmethod
    def _fields(args):
        values = {}
        index = 0
        while index < len(args):
            if args[index] in {"-f", "-F"} and index + 1 < len(args):
                key, _, value = args[index + 1].partition("=")
                if key.endswith("[]"):
                    values.setdefault(key, []).append(value)
                else:
                    values[key] = value
                index += 2
            else:
                index += 1
        return values

    @staticmethod
    def _page(items, fields):
        rows = list(reversed(items))
        page = int(fields.get("page", "1"))
        per_page = int(fields.get("per_page", "30"))
        start = (page - 1) * per_page
        return [dict(item) for item in rows[start:start + per_page]]

    def api(self, path, *args):
        self.calls.append((path, args))
        method = args[args.index("-X") + 1] if "-X" in args else "GET"
        fields = self._fields(args)
        if (method, path) in self.failures:
            raise self.failures.pop((method, path))
        if path == "pulls" and method == "GET":
            return self._page(self.pulls, fields)
        if path == "pulls" and method == "POST":
            branch = fields["head"]
            head_sha = branch.rsplit("/", 1)[-1]
            number = self.next_pr
            self.next_pr += 1
            pr = {
                "number": number,
                "state": "open",
                "merged_at": None,
                "html_url": f"https://github.com/{REPOSITORY}/pull/{number}",
                "title": fields.get("title", ""),
                "body": fields.get("body", ""),
                "user": {"login": promotion.BOT_LOGIN, "type": promotion.BOT_TYPE},
                "head": {"sha": head_sha, "ref": branch, "repo": {"full_name": REPOSITORY}},
                "base": {"ref": "main", "sha": self.main_sha, "repo": {"full_name": REPOSITORY}},
            }
            self.pulls.append(pr)
            if self.after_pull_create is not None:
                callback, self.after_pull_create = self.after_pull_create, None
                callback()
            return dict(pr)
        if path == "issues" and method == "GET":
            return self._page(self.issues, fields)
        if path == "issues" and method == "POST":
            number = self.next_issue
            self.next_issue += 1
            issue = {
                "number": number,
                "state": "open",
                "title": fields.get("title", ""),
                "body": fields.get("body", ""),
                "labels": [{"name": label} for label in fields.get("labels[]", [])],
                "user": {"login": promotion.BOT_LOGIN, "type": promotion.BOT_TYPE},
                "html_url": f"https://github.com/{REPOSITORY}/issues/{number}",
            }
            self.issues.append(issue)
            return dict(issue)
        if path == f"actions/workflows/{promotion.VERIFY}/runs" and method == "GET":
            runs = [
                run for run in self.verify_runs
                if (not fields.get("branch") or run.get("head_branch") == fields["branch"])
                and (not fields.get("head_sha") or run.get("head_sha") == fields["head_sha"])
                and (not fields.get("event") or run.get("event") == fields["event"])
            ]
            return {"workflow_runs": [dict(run) for run in runs]}
        if path.startswith("actions/runs/") and path.endswith("/jobs"):
            run_id = int(path.split("/")[2])
            return {"jobs": [dict(job) for job in self.run_jobs.get(run_id, [])]}
        if path.startswith("actions/runs/") and path.count("/") == 2:
            run_id = int(path.split("/")[2])
            for run in self.verify_runs:
                if run["id"] == run_id:
                    return dict(run)
            raise KeyError(path)
        if path == f"actions/workflows/{promotion.VERIFY}/dispatches" and method == "POST":
            self.dispatch_calls.append(fields)
            branch = fields["ref"]
            sha = fields["inputs[expected_head_sha]"]
            run_id = self.next_run
            self.next_run += 1
            self.verify_runs.append({
                "id": run_id,
                "status": "in_progress",
                "conclusion": None,
                "run_attempt": 1,
                "event": "workflow_dispatch",
                "head_branch": branch,
                "head_sha": sha,
                "path": f".github/workflows/{promotion.VERIFY}",
                "repository": {"full_name": REPOSITORY},
                "head_repository": {"full_name": REPOSITORY},
            })
            self.run_jobs[run_id] = []
            return {"workflow_run_id": run_id}
        raise AssertionError(f"unexpected GitHub API call: {method} {path} {args}")


@contextmanager
def bare_origin_fixture(root):
    bare = root / "origin.git"
    work = root / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=work, text=True).strip()

    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("remote", "add", "origin", str(bare))
    (work / "README.md").write_text("base\n", encoding="utf-8")
    (work / "manifest.json").write_text("{}\n", encoding="utf-8")
    (work / "reports").mkdir()
    (work / "reports" / "latest-verification.json").write_text("{}\n", encoding="utf-8")
    for name in ("docs", "fixtures", "schemas"):
        (work / name).mkdir()
        (work / name / ".keep").write_text("", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    git("push", "origin", "HEAD:refs/heads/main")
    previous = Path.cwd()
    os.chdir(work)
    try:
        yield work, bare, base
    finally:
        os.chdir(previous)


def install_fake_apply(fake):
    def fake_run(command, **kwargs):
        if "scripts/apply-runtime-freshness-import.py" not in command:
            raise AssertionError(f"unexpected subprocess.run: {command}")
        run_id = command[command.index("--producer-run-url") + 1].rsplit("/", 1)[-1]
        revision = command[command.index("--producer-revision") + 1]
        attempt = int(command[command.index("--fast-forward-run-attempt") + 1])
        artifact = command[command.index("--fast-forward-artifact-sha256") + 1]
        base = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        write_candidate_files(Path.cwd(), base, revision, run_id, attempt, artifact)
        return SimpleNamespace(returncode=0)

    return fake_run


@contextmanager
def promoter_patches(fake, base, root):
    with (
        patch.object(promotion, "subprocess", SubprocessProxy(install_fake_apply(fake))),
        patch.object(promotion, "api", fake.api),
        patch.object(verified, "api", fake.api),
        patch.object(promotion, "download", return_value=(base, 1, ARTIFACT_SHA)),
    ):
        yield


def push_main_advance(bare, root, message="advance main"):
    advanced = Path(tempfile.mkdtemp(prefix="advance-", dir=root))
    clone_env = {**os.environ, "GIT_ALLOW_PROTOCOL": "file"}
    subprocess.run(
        ["git", "clone", "-q", "-b", "main", str(bare), str(advanced)],
        check=True, env=clone_env,
    )
    for key, value in (
        ("user.email", "advance@example.invalid"), ("user.name", "Advance"),
    ):
        subprocess.run(["git", "config", key, value], cwd=advanced, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-m", message], cwd=advanced, check=True)
    new_main = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=advanced, text=True).strip()
    subprocess.run(
        ["git", "push", "origin", "HEAD:refs/heads/main"],
        cwd=advanced, check=True, env=clone_env,
    )
    return new_main


def append_unrelated_history(fake, count=100):
    for index in range(count):
        fake.pulls.append({
            "number": 10000 + index,
            "state": "open",
            "merged_at": None,
            "user": {"login": promotion.BOT_LOGIN, "type": promotion.BOT_TYPE},
            "head": {
                "sha": f"{index:040x}",
                "ref": f"unrelated/branch-{index}",
                "repo": {"full_name": REPOSITORY},
            },
            "base": {
                "ref": "main",
                "sha": fake.main_sha,
                "repo": {"full_name": REPOSITORY},
            },
            "body": f"unrelated PR {index}",
        })
        fake.issues.append({
            "number": 20000 + index,
            "state": "open",
            "title": f"unrelated issue {index}",
            "body": f"unrelated issue body {index}",
            "labels": [{"name": "type:task"}, {"name": "status:in-review"}],
            "user": {"login": promotion.BOT_LOGIN, "type": promotion.BOT_TYPE},
            "html_url": f"https://github.com/{REPOSITORY}/issues/{20000 + index}",
        })


class PromotionTest(unittest.TestCase):
    def run_promotion(self):
        return promotion.promote(99, "f" * 40, 1, "c" * 64, Path("/artifact"), Path("/datapan"))

    def test_download_retains_exact_zip_and_external_producer_metadata(self):
        receipt = b'{"run_id":"99"}\n'
        report = b'{"results":[]}\n'
        archive_bytes = BytesIO()
        with ZipFile(archive_bytes, "w") as archive:
            archive.writestr("verification.json", report)
            archive.writestr("run-receipt.json", receipt)
        blob = archive_bytes.getvalue()
        digest = verified.digest(blob)
        pin = {"id": 99, "run_number": 125, "head_sha": "f" * 40, "run_attempt": 2, "event": "schedule"}
        started = "2026-10-01T12:00:00Z"
        producer = {**pin, "status": "completed", "conclusion": "success", "run_started_at": started}
        record = {"id": 17, "name": "runtime-freshness-99-consolidated", "expired": False,
                  "created_at": started, "size_in_bytes": len(blob), "digest": f"sha256:{digest}"}
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            with (
                patch.object(promotion, "exact_run", return_value=producer) as exact,
                patch.object(promotion, "api", side_effect=[producer, {"total_count": 1, "artifacts": [record]}]),
                patch.object(promotion, "command", return_value=blob),
            ):
                self.assertEqual(promotion.download(99, 2, directory), (pin["head_sha"], 2, digest))
            self.assertEqual(exact.call_args.kwargs["sha"], pin["head_sha"])
            self.assertEqual((directory / "receipt.zip").read_bytes(), blob)
            self.assertEqual((directory / "verification.json").read_bytes(), report)
            self.assertEqual((directory / "run-receipt.json").read_bytes(), receipt)
            self.assertEqual((directory / "meta").read_bytes(), f"17\tsha256:{digest}\n".encode())
            self.assertEqual(json.loads((directory / "producer.json").read_bytes()), pin)

    def test_apply_timeout_exits_without_commit_verification_pr_or_main_write(self):
        base, revision, artifact_sha = "a" * 40, "f" * 40, "c" * 64
        argv = ["promote", "--run-id", "99", "--datapan", "/datapan"]
        with (
            patch.object(promotion.sys, "argv", argv),
            patch.object(promotion.sys, "stderr", new_callable=StringIO) as stderr,
            patch.object(promotion, "download", return_value=(revision, 1, artifact_sha)),
            patch.object(promotion, "git", return_value=base) as git,
            patch.object(promotion.subprocess, "run", side_effect=subprocess.TimeoutExpired(
                "scripts/apply-runtime-freshness-import.py", 1200,
            )) as run,
            patch.object(promotion, "api") as api,
            patch.object(promotion, "exact_release_state") as verify,
            patch.object(promotion, "create_review_pr") as create_pr,
        ):
            self.assertEqual(promotion.main(), 1)
        self.assertIn("timed out after 1200 seconds", stderr.getvalue())
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][1:4], ["-I", "-B", "scripts/apply-runtime-freshness-import.py"])
        self.assertEqual(run.call_args.kwargs["timeout"], 1200)
        self.assertEqual(git.call_args_list, [
            call("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main"),
            call("rev-parse", "origin/main"),
            call("merge-base", "--is-ancestor", revision, base),
            call("checkout", "--detach", base),
        ])
        api.assert_not_called()
        verify.assert_not_called()
        create_pr.assert_not_called()

    def test_only_generation_child_defers_completeness_regressions(self):
        skip = "REGISTRY_TEST_SKIP_COMPLETENESS_REGRESSION"
        with (
            patch.dict(promotion.os.environ, {skip: "0"}),
            patch.object(promotion, "git", return_value=""),
            patch.object(promotion.subprocess, "run") as run,
        ):
            self.assertIsNone(promotion.prepare("a" * 40, 99, "f" * 40, 1, "c" * 64, Path("/artifact"), Path("/datapan")))
            self.assertEqual(promotion.os.environ[skip], "0")
        self.assertEqual(run.call_args.args[0][1:4], ["-I", "-B", "scripts/apply-runtime-freshness-import.py"])
        self.assertIn("--producer-bundle", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["env"][skip], "1")
        self.assertTrue(run.call_args.kwargs["check"])

    def test_unchanged_admitted_import_creates_no_request_or_api_call(self):
        with (
            patch.object(promotion, "git", side_effect=lambda *a, **k: "a" * 40 if a[0] == "rev-parse" else ""),
            patch.object(promotion, "prepare", return_value=None),
            patch.object(promotion, "api") as api,
            patch.object(promotion, "remote_tip") as tip,
        ):
            status = self.run_promotion()
        self.assertEqual(status, "admitted")
        api.assert_not_called()
        tip.assert_not_called()

    def test_advanced_main_rebuilds_before_opening_review_request(self):
        bases = ["a" * 40, "b" * 40]
        heads = ["d" * 40, "e" * 40]
        record = {"run_id": "99", "base": "b" * 40, "head": "e" * 40, "branch": promotion.BRANCH_PREFIX + "e" * 40}

        def fake_git(*args, **kwargs):
            if args[0] == "rev-parse":
                return bases.pop(0)
            return ""

        def fake_tip(ref="refs/heads/main"):
            if ref == "refs/heads/main":
                return "b" * 40
            if ref == f"refs/heads/{promotion.BRANCH_PREFIX}{'e' * 40}":
                return "e" * 40
            raise AssertionError(f"unexpected remote ref {ref}")

        with (
            patch.object(promotion, "git", side_effect=fake_git) as git,
            patch.object(promotion, "prepare", side_effect=heads) as prepare,
            patch.object(promotion, "find_review_request", return_value=None),
            patch.object(promotion, "remote_tip", side_effect=fake_tip),
            patch.object(promotion, "candidate_record", return_value=record) as candidate,
            patch.object(promotion, "ensure_tracking_issue", return_value={"number": 7, "url": ""}),
            patch.object(promotion, "create_review_pr", return_value=8) as create_pr,
            patch.object(promotion, "exact_release_state", return_value=None),
        ):
            status = self.run_promotion()
        self.assertEqual(status, "pending-review")
        self.assertEqual([call.args[0] for call in prepare.call_args_list], ["a" * 40, "b" * 40])
        self.assertEqual(candidate.call_args.args[:2], ("b" * 40, "e" * 40))
        self.assertTrue(any(
            args.args[0] == "push" and args.args[2] == f"{'e' * 40}:refs/heads/{promotion.BRANCH_PREFIX}{'e' * 40}"
            for args in git.call_args_list
        ))
        create_pr.assert_called_once()

    def test_exact_release_state_dispatches_once_when_missing_without_polling(self):
        with (
            patch.object(promotion, "api", return_value={"workflow_runs": []}),
            patch.object(promotion, "dispatch") as dispatch,
        ):
            self.assertIsNone(promotion.exact_release_state("branch", "d" * 40, dispatch_if_missing=True))
        dispatch.assert_called_once_with(promotion.VERIFY, "branch", {"expected_head_sha": "d" * 40})

    def test_exact_release_state_pending_then_success_or_failure(self):
        run = {"id": 101, "status": "in_progress", "conclusion": None, "run_attempt": 1}
        with (
            patch.object(promotion, "api", return_value={"workflow_runs": [{"id": 101}]}),
            patch.object(promotion, "exact_run", return_value=run),
            patch.object(promotion, "dispatch") as dispatch,
        ):
            self.assertIsNone(promotion.exact_release_state("branch", "d" * 40, dispatch_if_missing=True))
        dispatch.assert_not_called()
        completed = {**run, "status": "completed", "conclusion": "success"}
        jobs = {"jobs": [{"name": name, "conclusion": "success"} for name in promotion.EXACT_CHECK_JOBS]}
        with (
            patch.object(promotion, "api", side_effect=[{"workflow_runs": [{"id": 101}]}, jobs]),
            patch.object(promotion, "exact_run", return_value=completed),
        ):
            self.assertIs(promotion.exact_release_state("branch", "d" * 40, dispatch_if_missing=True), True)
        with (
            patch.object(promotion, "api", return_value={"workflow_runs": [{"id": 101}]}),
            patch.object(promotion, "exact_run", return_value={**completed, "conclusion": "failure"}),
        ):
            self.assertIs(promotion.exact_release_state("branch", "d" * 40, dispatch_if_missing=True), False)
        with (
            patch.object(promotion, "api", side_effect=[{"workflow_runs": [{"id": 101}]}, {"jobs": jobs["jobs"][:1]}]),
            patch.object(promotion, "exact_run", return_value=completed),
        ):
            self.assertIs(promotion.exact_release_state("branch", "d" * 40, dispatch_if_missing=True), False)

    def test_exact_release_state_uses_shared_async_catalogue_helper_when_available(self):
        shared = unittest.mock.Mock(return_value=True)
        with patch.object(verified, "exact_release_state", shared, create=True):
            self.assertIs(promotion.exact_release_state("branch", "d" * 40, dispatch_if_missing=True), True)
        shared.assert_called_once_with("branch", "d" * 40, dispatch_if_missing=True)

    def test_exact_release_state_rejects_mismatched_workflow_run_identity(self):
        head, wrong_head = "d" * 40, "e" * 40
        branch = promotion.BRANCH_PREFIX + head
        wrong_run = {
            "status": "completed", "conclusion": "success", "head_sha": wrong_head,
            "head_branch": branch, "path": ".github/workflows/verify-release.yml",
            "event": "workflow_dispatch", "repository": {"full_name": REPOSITORY},
            "head_repository": {"full_name": REPOSITORY},
        }
        with (
            patch.object(promotion, "api", return_value={"workflow_runs": [{"id": 101}]}),
            patch.object(verified, "api", side_effect=[{"workflow_runs": [{"id": 101}]}, wrong_run]) as api,
            self.assertRaisesRegex(verified.GateError, "workflow_run_identity_mismatch"),
        ):
            promotion.exact_release_state(branch, head, dispatch_if_missing=True)
        self.assertEqual(api.call_args_list[0], call("actions/runs/101"))

    def test_promote_never_references_direct_land_writer(self):
        import ast

        source = (ROOT / "scripts/promote_runtime_freshness_import.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = []
        called = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.Call):
                func = node.func
                called.append(func.id if isinstance(func, ast.Name) else (
                    func.attr if isinstance(func, ast.Attribute) else ""
                ))
        self.assertNotIn("land", imported)
        self.assertNotIn("land", called)
        self.assertNotIn("exact_release_check", called)
        self.assertNotIn("--delete", source)
        self.assertNotIn("time.sleep", source)

    def test_workflow_checker_accepts_review_handoff_and_rejects_unsafe_mutations(self):
        checker = ROOT / "scripts/check-runtime-freshness-import-workflow.py"
        ok = subprocess.run([sys.executable, str(checker)], cwd=ROOT, text=True,
                            capture_output=True, check=False)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("review candidate PR", ok.stdout)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".github/workflows").mkdir(parents=True)
            (root / "scripts").mkdir()
            workflow = (ROOT / ".github/workflows/runtime-freshness-import.yml").read_text(encoding="utf-8")
            script = (ROOT / "scripts/promote_runtime_freshness_import.py").read_text(encoding="utf-8")
            (root / ".github/workflows/runtime-freshness-import.yml").write_text(workflow, encoding="utf-8")
            (root / "scripts/promote_runtime_freshness_import.py").write_text(script, encoding="utf-8")
            for target, mutated in (
                ("workflow", workflow.replace("issues: write", "issues: read")),
                ("workflow", workflow + "\n# gh pr merge --auto\n"),
                ("script", script.replace("Closes #", "Relates #")),
                ("script", script + "\nimport time\n"),
                ("script", script.replace(
                    'f"{head}:refs/heads/{branch}"', 'f"{head}:refs/heads/main"',
                )),
            ):
                (root / ".github/workflows/runtime-freshness-import.yml").write_text(workflow, encoding="utf-8")
                (root / "scripts/promote_runtime_freshness_import.py").write_text(script, encoding="utf-8")
                path = root / (".github/workflows/runtime-freshness-import.yml" if target == "workflow"
                               else "scripts/promote_runtime_freshness_import.py")
                path.write_text(mutated, encoding="utf-8")
                failed = subprocess.run([sys.executable, str(checker)], cwd=root, text=True,
                                        capture_output=True, check=False)
                self.assertEqual(failed.returncode, 1, (target, mutated[:80]))
                self.assertIn("FAIL", failed.stderr)

    def test_real_changed_candidate_opens_linked_review_pr_and_keeps_main_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                with (
                    patch.object(promotion, "subprocess", SubprocessProxy(install_fake_apply(fake))),
                    patch.object(promotion, "api", fake.api),
                    patch.object(verified, "api", fake.api),
                    patch.object(promotion, "download", return_value=(base, 1, ARTIFACT_SHA)),
                ):
                    status = promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertEqual(status, "pending-review")
                    main_after = subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip()
                    self.assertEqual(main_after, base)
                    self.assertEqual(len(fake.issues), 1)
                    self.assertEqual(len(fake.pulls), 1)
                    issue = fake.issues[0]
                    pr = fake.pulls[0]
                    head = pr["head"]["sha"]
                    self.assertEqual(pr["head"]["ref"], promotion.BRANCH_PREFIX + head)
                    self.assertIn(f"Closes #{issue['number']}", pr["body"])
                    self.assertEqual(pr["body"].count(f"Closes #{issue['number']}"), 1)
                    self.assertIn("## Observation receipt", pr["body"])
                    self.assertIn("## Candidate diff", pr["body"])
                    self.assertIn("runtime-freshness-import-review run=123", pr["body"])
                    self.assertIn("gira ticket finish", pr["body"])
                    self.assertIn(
                        "scripts/local-reviewer.py verify-merge --repo "
                        f"{REPOSITORY} --pr <PR> --head-sha {head}",
                        pr["body"],
                    )
                    self.assertIn("native approval alone is insufficient", pr["body"].lower())
                    self.assertLess(
                        pr["body"].index("scripts/local-reviewer.py verify-merge"),
                        pr["body"].index(
                            f"gira ticket finish {issue['number']} --repo {REPOSITORY} "
                            f"--expect-head {head} --apply"
                        ),
                    )
                    self.assertIn(
                        "scripts/local-reviewer.py verify-merge --repo "
                        f"{REPOSITORY} --pr <PR> --head-sha {head}",
                        issue["body"],
                    )
                    self.assertIn("Diff sha256:", pr["body"])
                    self.assertIn("reports/runtime-freshness-import-admissions/123.json", pr["body"])
                    self.assertIn("reports/runtime-freshness-imports/123.json", pr["body"])
                    self.assertIn("Observation receipt", issue["body"])
                    self.assertIn("runtime-freshness-import-issue run=123", issue["body"])
                    self.assertEqual(
                        [label["name"] for label in issue["labels"]],
                        list(promotion.ISSUE_LABELS),
                    )
                    self.assertEqual(list(promotion.ISSUE_LABELS), ["type:task", "status:in-review"])
                    for heading in promotion.GIRA_REQUIRED_SECTIONS:
                        self.assertIn(f"## {heading}\n", issue["body"])
                    self.assertIn("- Candidate head `", issue["body"])
                    acceptance = issue["body"].split("## Acceptance Criteria\n")[1].split("\n## ")[0]
                    self.assertIn("The handoff requires independent recorded review", acceptance)
                    self.assertNotIn("APPROVED", acceptance)
                    self.assertIn("After review, mandatory before merge:", issue["body"])
                    self.assertNotIn("_No response_", issue["body"])
                    self.assertIn("`request_review`", issue["body"])
                    self.assertIn(
                        f"gira ticket review --repo {REPOSITORY} --ticket <TICKET> --json",
                        issue["body"],
                    )
                    request_review = (
                        f"gira ticket review --repo {REPOSITORY} --ticket {issue['number']} --json"
                    )
                    self.assertIn(request_review, pr["body"])
                    self.assertLess(
                        pr["body"].index(request_review),
                        pr["body"].index("scripts/local-reviewer.py verify-merge"),
                    )
                    branch_ref = subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", f"refs/heads/{promotion.BRANCH_PREFIX}{head}"],
                        text=True,
                    ).strip()
                    self.assertEqual(branch_ref, head)
                    self.assertEqual(len(fake.dispatch_calls), 1)
                    dispatch = fake.dispatch_calls[0]
                    self.assertEqual(dispatch["ref"], promotion.BRANCH_PREFIX + head)
                    self.assertEqual(dispatch["inputs[expected_head_sha]"], head)
                    self.assertEqual(len(fake.verify_runs), 1)
                    self.assertEqual(fake.verify_runs[0]["status"], "in_progress")
                    for path, args in fake.calls:
                        method = args[args.index("-X") + 1] if "-X" in args else "GET"
                        self.assertIn(method, {"GET", "POST"})
                        self.assertFalse(path.endswith("/merge"))

                    # Repeat with unchanged input: reuse the open PR and issue, no duplicate request.
                    status = promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertEqual(status, "pending-review")
                    self.assertEqual(len(fake.issues), 1)
                    self.assertEqual(len(fake.pulls), 1)
                    self.assertEqual(len(fake.dispatch_calls), 1)
                    self.assertEqual(
                        subprocess.check_output(
                            ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                        ).strip(),
                        base,
                    )

                    # Exact verification eventually passes; still no merge or main write.
                    run = fake.verify_runs[0]
                    run.update(status="completed", conclusion="success")
                    fake.run_jobs[run["id"]] = [
                        {"name": name, "conclusion": "success"} for name in promotion.EXACT_CHECK_JOBS
                    ]
                    status = promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertEqual(status, "pending-review")
                    self.assertEqual(len(fake.issues), 1)
                    self.assertEqual(len(fake.pulls), 1)
                    self.assertEqual(
                        subprocess.check_output(
                            ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                        ).strip(),
                        base,
                    )

                    # Failed exact verification fails closed while retaining candidate and PR.
                    run.update(conclusion="failure")
                    with self.assertRaisesRegex(verified.GateError, "exact_release_validation_failed"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertEqual(len(fake.issues), 1)
                    self.assertEqual(len(fake.pulls), 1)
                    self.assertEqual(fake.pulls[0]["state"], "open")
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), base)
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse",
                         f"refs/heads/{promotion.BRANCH_PREFIX}{head}"], text=True,
                    ).strip(), head)

                    # A denied (closed unmerged) request fails closed without duplicates or main write.
                    fake.pulls[0]["state"] = "closed"
                    fake.pulls[0]["merged_at"] = None
                    with self.assertRaisesRegex(verified.GateError, "candidate_pr_rejected_not_merged"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertEqual(len(fake.issues), 1)
                    self.assertEqual(len(fake.pulls), 1)
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), base)

    def test_stale_legitimate_request_fails_closed_with_actionable_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                with promoter_patches(fake, base, root):
                    self.assertEqual(
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan"),
                        "pending-review",
                    )
                    old_head = fake.pulls[0]["head"]["sha"]
                    old_branch = promotion.BRANCH_PREFIX + old_head
                    new_main = push_main_advance(bare, root)
                    self.assertNotEqual(new_main, base)
                    dispatch_count = len(fake.dispatch_calls)
                    with self.assertRaisesRegex(
                        verified.GateError, "stale_candidate_review_request",
                    ) as caught:
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    message = str(caught.exception)
                    self.assertIn(f"PR #{fake.pulls[0]['number']}", message)
                    self.assertIn("close the stale PR", message)
                    self.assertIn("different run ID", message)
                    self.assertIn("Do not retry the same run ID", message)
                    self.assertIn("Tracking-issue lookup is keyed by run ID", message)
                    self.assertEqual(len(fake.dispatch_calls), dispatch_count)
                    self.assertEqual(len(fake.issues), 1)
                    self.assertEqual(len(fake.pulls), 1)
                    self.assertEqual(fake.pulls[0]["head"]["sha"], old_head)
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), new_main)
                    refs = subprocess.check_output(
                        ["git", "--git-dir", str(bare), "for-each-ref", "--format=%(refname) %(objectname)"],
                        text=True,
                    ).splitlines()
                    automation_refs = [row for row in refs if "runtime-freshness-verified" in row]
                    self.assertEqual(automation_refs, [f"refs/heads/{old_branch} {old_head}"])

    def test_main_exits_zero_for_pending_review_and_retains_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                with (
                    patch.object(promotion, "subprocess", SubprocessProxy(install_fake_apply(fake))),
                    patch.object(promotion, "api", fake.api),
                    patch.object(verified, "api", fake.api),
                    patch.object(promotion, "download", return_value=(base, 1, ARTIFACT_SHA)),
                    patch.object(promotion.sys, "argv", [
                        "promote_runtime_freshness_import.py", "--run-id", "123",
                        "--run-attempt", "1", "--datapan", str(root / "datapan"),
                    ]),
                ):
                    self.assertEqual(promotion.main(), 0)
                self.assertEqual(len(fake.pulls), 1)
                self.assertEqual(fake.pulls[0]["state"], "open")
                self.assertEqual(subprocess.check_output(
                    ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                ).strip(), base)


    def test_unrelated_or_stale_open_request_is_rejected_without_dispatch(self):
        cases = (
            (
                "unrelated-author",
                {"login": "unrelated-author", "type": "User"},
                {"base": "1" * 40, "head": "4" * 40},
                "freshness_review_request_untrusted_owner",
            ),
            (
                "mismatched-bot",
                {"login": promotion.BOT_LOGIN, "type": promotion.BOT_TYPE},
                {"base": "1" * 40, "head": "4" * 40},
                "stale_candidate_review_request",
            ),
        )
        for name, user, identity, expected in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with bare_origin_fixture(root) as (work, bare, base):
                    fake = FakeGitHub(base)
                    fake.pulls.append({
                        "number": 44,
                        "state": "open",
                        "merged_at": None,
                        "user": user,
                        "head": {
                            "sha": identity["head"],
                            "ref": promotion.BRANCH_PREFIX + identity["head"],
                            "repo": {"full_name": REPOSITORY},
                        },
                        "base": {
                            "ref": "main",
                            "sha": identity["base"],
                            "repo": {"full_name": REPOSITORY},
                        },
                        "body": (
                            f"<!-- runtime-freshness-import-review run=123 attempt=1 "
                            f"artifact={ARTIFACT_SHA} base={identity['base']} "
                            f"head={identity['head']} -->\nCloses #5\n"
                        ),
                    })
                    with promoter_patches(fake, base, root):
                        with self.assertRaisesRegex(verified.GateError, expected):
                            promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertEqual(fake.dispatch_calls, [])
                    self.assertEqual(fake.issues, [])
                    self.assertEqual(len(fake.pulls), 1)
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), base)
                    refs = subprocess.check_output(
                        ["git", "--git-dir", str(bare), "for-each-ref", "--format=%(refname)"],
                        text=True,
                    ).splitlines()
                    self.assertFalse(any("runtime-freshness-verified" in ref for ref in refs))

    def test_matched_retry_rejects_tampered_body_issue_and_remote_tip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                with promoter_patches(fake, base, root):
                    self.assertEqual(
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan"),
                        "pending-review",
                    )
                    pr = fake.pulls[0]
                    issue = fake.issues[0]
                    head = pr["head"]["sha"]
                    branch = promotion.BRANCH_PREFIX + head
                    fake.dispatch_calls.clear()

                    original_pr_body = pr["body"]
                    pr["body"] = original_pr_body.replace(
                        f"Closes #{issue['number']}", f"Related #{issue['number']}",
                    )
                    with self.assertRaisesRegex(verified.GateError, "closing_link"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    pr["body"] = original_pr_body

                    pr["body"] = original_pr_body.replace("Diff sha256:", "Diff:")
                    with self.assertRaisesRegex(verified.GateError, "freshness_review_body_receipt_mismatch"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    pr["body"] = original_pr_body

                    for side in ("head", "base"):
                        original_side_repo = pr[side]["repo"]
                        pr[side]["repo"] = {"full_name": "other/repository"}
                        with self.assertRaisesRegex(verified.GateError, "repository_mismatch"):
                            promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                        pr[side]["repo"] = original_side_repo

                    original_pr_user = pr["user"]
                    pr["user"] = {"login": "unrelated-author", "type": "User"}
                    with self.assertRaisesRegex(verified.GateError, "freshness_review_request_untrusted_owner"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    pr["user"] = original_pr_user

                    issue["pull_request"] = {"url": "https://github.com/example/pull/9"}
                    with self.assertRaisesRegex(verified.GateError, "freshness_tracking_issue_is_pull_request"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    del issue["pull_request"]

                    original_issue_user = issue["user"]
                    issue["user"] = {"login": "unrelated-author", "type": "User"}
                    with self.assertRaisesRegex(verified.GateError, "freshness_tracking_issue_untrusted_owner"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    issue["user"] = original_issue_user

                    issue["state"] = "closed"
                    with self.assertRaisesRegex(verified.GateError, "freshness_tracking_issue_not_open"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    issue["state"] = "open"

                    original_issue_labels = issue["labels"]
                    issue["labels"] = [{"name": "type:task"}]
                    with self.assertRaisesRegex(
                        verified.GateError, "freshness_tracking_issue_labels_invalid",
                    ):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    issue["labels"] = original_issue_labels

                    original_issue_body = issue["body"]
                    issue["body"] = original_issue_body.replace("Diff sha256:", "Diff:")
                    with self.assertRaisesRegex(verified.GateError, "freshness_tracking_issue_receipt_mismatch"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    issue["body"] = original_issue_body.replace(
                        "## Acceptance Criteria", "## Acceptance",
                    )
                    with self.assertRaisesRegex(
                        verified.GateError, "freshness_tracking_issue_gira_readiness_invalid",
                    ):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    issue["body"] = original_issue_body

                    # The candidate branch exists remotely but its real tip is no longer exact.
                    subprocess.run(
                        ["git", "commit", "--allow-empty", "-m", "move candidate branch"],
                        cwd=work, check=True,
                    )
                    subprocess.run(
                        ["git", "push", "origin", f"HEAD:refs/heads/{branch}"],
                        cwd=work, check=True,
                    )
                    with self.assertRaisesRegex(verified.GateError, "candidate_branch_tip_mismatch"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")

                    self.assertEqual(fake.dispatch_calls, [])
                    self.assertEqual(len(fake.issues), 1)
                    self.assertEqual(len(fake.pulls), 1)
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), base)

    def test_partial_failures_resume_without_duplicate_requests_or_early_dispatch(self):
        cases = (
            ("issue-create", ("POST", "issues")),
            ("pr-create", ("POST", "pulls")),
            ("dispatch", ("POST", f"actions/workflows/{promotion.VERIFY}/dispatches")),
        )
        for name, failure in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with bare_origin_fixture(root) as (work, bare, base):
                    fake = FakeGitHub(base)
                    fake.failures[failure] = OSError(f"simulated {name} failure")
                    with promoter_patches(fake, base, root):
                        with self.assertRaises(OSError):
                            promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                        self.assertEqual(subprocess.check_output(
                            ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                        ).strip(), base)
                        self.assertEqual(len(fake.dispatch_calls), 0)
                        self.assertEqual(len(fake.pulls), 0 if name != "dispatch" else 1)
                        self.assertEqual(len(fake.issues), 0 if name == "issue-create" else 1)
                        refs = subprocess.check_output(
                            ["git", "--git-dir", str(bare), "for-each-ref", "--format=%(refname)"],
                            text=True,
                        ).splitlines()
                        self.assertEqual(
                            len([ref for ref in refs if "runtime-freshness-verified" in ref]), 1,
                        )

                        status = promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                        self.assertEqual(status, "pending-review")
                        self.assertEqual(len(fake.issues), 1)
                        self.assertEqual(len(fake.pulls), 1)
                        self.assertEqual(len(fake.dispatch_calls), 1)
                        self.assertEqual(subprocess.check_output(
                            ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                        ).strip(), base)

    def test_main_advance_after_review_request_writes_fails_closed_without_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                fake.after_pull_create = lambda: push_main_advance(bare, root, "advance during writes")
                with promoter_patches(fake, base, root):
                    with self.assertRaisesRegex(
                        verified.GateError, "stale_candidate_review_request",
                    ) as caught:
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                self.assertIn("close the stale PR", str(caught.exception))
                self.assertIn("different run ID", str(caught.exception))
                self.assertIn("Do not retry the same run ID", str(caught.exception))
                self.assertEqual(fake.dispatch_calls, [])
                self.assertEqual(len(fake.issues), 1)
                self.assertEqual(len(fake.pulls), 1)
                self.assertEqual(fake.pulls[0]["state"], "open")
                new_main = subprocess.check_output(
                    ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                ).strip()
                self.assertNotEqual(new_main, base)
                head = fake.pulls[0]["head"]["sha"]
                self.assertEqual(subprocess.check_output(
                    ["git", "--git-dir", str(bare), "rev-parse",
                     f"refs/heads/{promotion.BRANCH_PREFIX}{head}"], text=True,
                ).strip(), head)

    def test_docs_require_pinned_local_verify_before_gira_finish_apply(self):
        text = (ROOT / "docs/release-cadence.md").read_text(encoding="utf-8")
        self.assertIn("scripts/local-reviewer.py verify-merge", text)
        self.assertIn("--head-sha", text)
        self.assertIn("native approval alone is insufficient", text.lower())
        self.assertIn("different run ID", text)
        self.assertIn("closed-unmerged request", text)
        compact = " ".join(text.split())
        self.assertIn("Tracking-issue lookup is keyed by run ID", compact)
        self.assertIn("bounded complete pagination", compact)
        self.assertIn("5,000 rows", compact)
        self.assertIn("fail closed", compact)
        self.assertIn("type:task", compact)
        self.assertIn("status:in-review", compact)
        self.assertIn("request_review", compact)
        self.assertIn("gira ticket review", compact)
        self.assertIn("Goal", compact)
        self.assertIn("Scope", compact)
        self.assertIn("Acceptance Criteria", compact)
        self.assertIn("Expected Delivery", compact)
        self.assertIn("Expected Evidence", compact)
        self.assertIn("Doctor Impact", compact)
        self.assertIn("duplicate row numbers", compact)
        self.assertIn("positive numeric `number`", compact)
        review_index = text.index("gira ticket review")
        verify_index = text.index("scripts/local-reviewer.py verify-merge")
        apply_index = text.index("gira ticket finish", verify_index)
        apply_index = text.index("--apply", apply_index)
        self.assertLess(review_index, verify_index)
        self.assertLess(verify_index, apply_index)

    def test_stale_closed_new_producer_run_succeeds_without_main_edit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                with promoter_patches(fake, base, root):
                    self.assertEqual(
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan"),
                        "pending-review",
                    )
                    old_issue = fake.issues[0]["number"]
                    old_pr = fake.pulls[0]
                    old_head = old_pr["head"]["sha"]
                    old_branch = promotion.BRANCH_PREFIX + old_head
                    self.assertEqual(len(fake.dispatch_calls), 1)

                    new_main = push_main_advance(bare, root, "advance main")
                    fake.main_sha = new_main
                    with self.assertRaisesRegex(
                        verified.GateError, "stale_candidate_review_request",
                    ) as stale:
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertIn("different run ID", str(stale.exception))
                    self.assertIn("close the stale PR", str(stale.exception))

                    # Closing the stale PR preserves rejection semantics for the same run ID.
                    old_pr["state"] = "closed"
                    old_pr["merged_at"] = None
                    with self.assertRaisesRegex(verified.GateError, "candidate_pr_rejected_not_merged"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertEqual(len(fake.dispatch_calls), 1)
                    self.assertEqual(len(fake.issues), 1)
                    self.assertEqual(len(fake.pulls), 1)
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), new_main)

                    # A new producer run ID is a fresh reviewable candidate against current main.
                    new_artifact = "d" * 64
                    status = promotion.promote(
                        124, new_main, 1, new_artifact, root, root / "datapan",
                    )
                    self.assertEqual(status, "pending-review")
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), new_main)
                    self.assertEqual(len(fake.issues), 2)
                    self.assertEqual(len(fake.pulls), 2)
                    old_issue_row = next(row for row in fake.issues if row["number"] == old_issue)
                    self.assertEqual(old_issue_row["state"], "open")
                    self.assertEqual(fake.pulls[0]["number"], old_pr["number"])
                    self.assertEqual(fake.pulls[0]["state"], "closed")
                    new_pr = fake.pulls[1]
                    new_issue = fake.issues[1]
                    self.assertEqual(new_pr["state"], "open")
                    self.assertNotEqual(new_pr["head"]["sha"], old_head)
                    self.assertEqual(new_pr["base"]["sha"], new_main)
                    self.assertIn(f"Closes #{new_issue['number']}", new_pr["body"])
                    self.assertIn("runtime-freshness-import-review run=124", new_pr["body"])
                    self.assertIn("runtime-freshness-import-issue run=124", new_issue["body"])
                    self.assertNotIn("runtime-freshness-import-review run=123", new_pr["body"])
                    refs = subprocess.check_output(
                        ["git", "--git-dir", str(bare), "for-each-ref", "--format=%(refname)"],
                        text=True,
                    ).splitlines()
                    self.assertIn(f"refs/heads/{old_branch}", refs)
                    new_branch = promotion.BRANCH_PREFIX + new_pr["head"]["sha"]
                    self.assertIn(f"refs/heads/{new_branch}", refs)
                    self.assertEqual(len(fake.dispatch_calls), 2)
                    self.assertEqual(fake.dispatch_calls[-1]["ref"], new_branch)
                    self.assertEqual(
                        fake.dispatch_calls[-1]["inputs[expected_head_sha]"],
                        new_pr["head"]["sha"],
                    )


    def test_paginated_history_finds_old_rejected_request_without_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                with promoter_patches(fake, base, root):
                    self.assertEqual(
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan"),
                        "pending-review",
                    )
                    old_pr = fake.pulls[0]
                    old_issue = fake.issues[0]["number"]
                    old_head = old_pr["head"]["sha"]
                    old_pr["state"] = "closed"
                    old_pr["merged_at"] = None
                    append_unrelated_history(fake, 100)
                    first_page = fake.api(
                        "pulls", "-X", "GET", "-f", "state=all", "-f", "base=main",
                        "-F", "per_page=100", "-F", "page=1",
                    )
                    self.assertEqual(len(first_page), 100)
                    self.assertFalse(any(row["number"] == old_pr["number"] for row in first_page))
                    second_page = fake.api(
                        "pulls", "-X", "GET", "-f", "state=all", "-f", "base=main",
                        "-F", "per_page=100", "-F", "page=2",
                    )
                    self.assertTrue(any(row["number"] == old_pr["number"] for row in second_page))
                    fake.dispatch_calls.clear()

                    with self.assertRaisesRegex(verified.GateError, "candidate_pr_rejected_not_merged"):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertEqual(fake.dispatch_calls, [])
                    self.assertEqual(len(fake.issues), 101)
                    self.assertEqual(len(fake.pulls), 101)
                    self.assertEqual(fake.issues[0]["number"], old_issue)
                    self.assertEqual(fake.pulls[0]["state"], "closed")
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), base)
                    refs = subprocess.check_output(
                        ["git", "--git-dir", str(bare), "for-each-ref", "--format=%(refname)"],
                        text=True,
                    ).splitlines()
                    self.assertEqual(
                        [ref for ref in refs if "runtime-freshness-verified" in ref],
                        [f"refs/heads/{promotion.BRANCH_PREFIX}{old_head}"],
                    )

    def test_paginated_history_reuses_old_open_request_without_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                with promoter_patches(fake, base, root):
                    self.assertEqual(
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan"),
                        "pending-review",
                    )
                    old_pr = fake.pulls[0]
                    old_issue = fake.issues[0]
                    append_unrelated_history(fake, 100)
                    fake.dispatch_calls.clear()
                    status = promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertEqual(status, "pending-review")
                    self.assertEqual(fake.dispatch_calls, [])
                    self.assertEqual(len(fake.issues), 101)
                    self.assertEqual(len(fake.pulls), 101)
                    self.assertEqual(fake.pulls[0]["state"], "open")
                    self.assertEqual(fake.pulls[0]["head"]["sha"], old_pr["head"]["sha"])
                    self.assertEqual(fake.issues[0]["number"], old_issue["number"])
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), base)

    def test_paginated_history_finds_old_stale_request_without_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                with promoter_patches(fake, base, root):
                    self.assertEqual(
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan"),
                        "pending-review",
                    )
                    new_main = push_main_advance(bare, root, "advance main")
                    fake.main_sha = new_main
                    append_unrelated_history(fake, 100)
                    fake.dispatch_calls.clear()
                    with self.assertRaisesRegex(
                        verified.GateError, "stale_candidate_review_request",
                    ):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertEqual(fake.dispatch_calls, [])
                    self.assertEqual(len(fake.issues), 101)
                    self.assertEqual(len(fake.pulls), 101)
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), new_main)

    def test_paginated_history_finds_old_partial_issue_on_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                fake.failures[("POST", "pulls")] = OSError("simulated PR create failure")
                with promoter_patches(fake, base, root):
                    with self.assertRaises(OSError):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    old_issue = fake.issues[0]
                    self.assertEqual(len(fake.issues), 1)
                    self.assertEqual(len(fake.pulls), 0)
                    append_unrelated_history(fake, 100)
                    status = promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                    self.assertEqual(status, "pending-review")
                    self.assertEqual(len(fake.issues), 101)
                    self.assertEqual(len(fake.pulls), 101)
                    self.assertEqual(len(fake.dispatch_calls), 1)
                    new_pr = next(
                        row for row in fake.pulls
                        if row["number"] != 10000 and row["number"] < 10000
                    )
                    self.assertIn(f"Closes #{old_issue['number']}", new_pr["body"])
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), base)

    def test_pagination_cap_and_malformed_pages_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                append_unrelated_history(fake, 250)
                with (
                    promoter_patches(fake, base, root),
                    patch.object(promotion, "MAX_LIST_PAGES", 2),
                ):
                    with self.assertRaisesRegex(
                        verified.GateError, "freshness_list_pagination_limit_exceeded",
                    ):
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan")
                self.assertEqual(fake.dispatch_calls, [])
                self.assertEqual(subprocess.check_output(
                    ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                ).strip(), base)
                refs = subprocess.check_output(
                    ["git", "--git-dir", str(bare), "for-each-ref", "--format=%(refname)"],
                    text=True,
                ).splitlines()
                self.assertFalse(any("runtime-freshness-verified" in ref for ref in refs))
                with (
                    patch.object(promotion, "api", side_effect=[
                        [f"not-a-row-{index}" for index in range(100)],
                    ]),
                ):
                    with self.assertRaisesRegex(verified.GateError, "freshness_list_page_invalid"):
                        promotion.api_list_all("issues", "-X", "GET", "-f", "state=all")
                with patch.object(promotion, "api", return_value={"not": "a list"}):
                    with self.assertRaisesRegex(verified.GateError, "freshness_list_page_invalid"):
                        promotion.api_list_all("pulls", "-X", "GET", "-f", "state=all")
                with patch.object(
                    promotion, "api",
                    return_value=[{"number": 1}, {"number": True}],
                ):
                    with self.assertRaisesRegex(verified.GateError, "freshness_list_row_invalid"):
                        promotion.api_list_all("issues", "-X", "GET", "-f", "state=all")
                with patch.object(
                    promotion, "api",
                    return_value=[{"number": 0}, {"number": "2"}],
                ):
                    with self.assertRaisesRegex(verified.GateError, "freshness_list_row_invalid"):
                        promotion.api_list_all("issues", "-X", "GET", "-f", "state=all")
                shifted_pages = [
                    [{"number": number} for number in range(1, 101)],
                    [{"number": 100}] + [{"number": number} for number in range(101, 200)],
                ]
                with patch.object(
                    promotion, "api", side_effect=shifted_pages,
                ):
                    with self.assertRaisesRegex(verified.GateError, "freshness_list_row_duplicate"):
                        promotion.api_list_all("pulls", "-X", "GET", "-f", "state=all")

    def test_paginated_history_operational_new_producer_succeeds_after_old_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with bare_origin_fixture(root) as (work, bare, base):
                fake = FakeGitHub(base)
                with promoter_patches(fake, base, root):
                    self.assertEqual(
                        promotion.promote(123, base, 1, ARTIFACT_SHA, root, root / "datapan"),
                        "pending-review",
                    )
                    fake.pulls[0]["state"] = "closed"
                    fake.pulls[0]["merged_at"] = None
                    append_unrelated_history(fake, 100)
                    fake.dispatch_calls.clear()
                    new_artifact = "d" * 64
                    status = promotion.promote(
                        124, base, 1, new_artifact, root, root / "datapan",
                    )
                    self.assertEqual(status, "pending-review")
                    self.assertEqual(len(fake.dispatch_calls), 1)
                    self.assertEqual(len(fake.issues), 102)
                    self.assertEqual(len(fake.pulls), 102)
                    new_pr = fake.pulls[-1]
                    new_issue = fake.issues[-1]
                    self.assertEqual(new_pr["state"], "open")
                    self.assertIn(f"Closes #{new_issue['number']}", new_pr["body"])
                    self.assertIn("runtime-freshness-import-review run=124", new_pr["body"])
                    self.assertIn("runtime-freshness-import-issue run=124", new_issue["body"])
                    self.assertNotEqual(new_pr["head"]["sha"], fake.pulls[0]["head"]["sha"])
                    self.assertEqual(fake.pulls[0]["state"], "closed")
                    self.assertEqual(subprocess.check_output(
                        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True,
                    ).strip(), base)
                    self.assertEqual(fake.dispatch_calls[0]["ref"], promotion.BRANCH_PREFIX + new_pr["head"]["sha"])


if __name__ == "__main__":
    unittest.main()
