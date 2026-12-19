import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/generate-completeness-proof-rollup.py"
SNAPSHOT_PATH = "reports/completeness-proof-rollup.json"
MARKDOWN_PATH = "reports/completeness-proof-rollup.md"
REGISTRY_PATH = "data/data-go-kr.registry.json"
OPERATION_MANIFEST_PATH = "reports/data-go-kr/operation-manifest.json"
EVALUATION_PATH = ".datapan/ci/current-release-evaluation.json"
RELEASE_MANIFEST_SCHEMA = "schemas/datapan.release-manifest.v1.schema.json"
AS_OF = "2026-10-20T00:00:00Z"
sys.path.insert(0, str(ROOT / "scripts"))
from replay_workspace import enter_fixture, replay_workspace, run_replay  # noqa: E402


def _git(root: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run_replay(
        ["git", *args], cwd=root, check=check, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"},
    )


class CurrentReleaseEvaluationTest(unittest.TestCase):
    """Exercise the manifest-outside evaluator against a real Git repository.

    The fixture borrows the repository's committed evidence inputs and object
    store, then commits a genuinely generated v2 snapshot. Classification,
    schema validation, and the CLI output path are asserted from real calls:
    no validator, rebuild, or git read is mocked.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.module = cls._load_module()
        cls.fixture = enter_fixture(
            cls.addClassCleanup, replay_workspace(prefix="completeness-current-release-")
        )
        checkout = cls.fixture / "checkout"
        run_replay(
            ["git", "init", "--quiet", str(checkout)], check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        # Borrow the repository object store read-only so the fixture can resolve
        # the admission commits its committed evidence names, without copying them.
        alternates = checkout / ".git/objects/info/alternates"
        alternates.parent.mkdir(parents=True, exist_ok=True)
        object_store = _git(ROOT, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.strip()
        alternates.write_text(object_store + "\n", encoding="utf-8")
        _git(checkout, "config", "user.email", "completeness-test@example.invalid")
        _git(checkout, "config", "user.name", "Completeness Test")
        _git(checkout, "fetch", "--no-tags", str(ROOT), "HEAD")
        fetched = _git(checkout, "rev-parse", "FETCH_HEAD").stdout.strip()
        _git(checkout, "checkout", "--quiet", "--detach", fetched)
        # Evidence admission commits are ancestors of the borrowed HEAD, and the
        # snapshot rebuild resolves them against the fetched trusted main.
        _git(checkout, "update-ref", "refs/remotes/origin/main", fetched)
        # Copy only the checked-out payload, never hydrate from a remote.
        shutil.copyfile(ROOT / REGISTRY_PATH, checkout / REGISTRY_PATH)
        cls._commit_generated_snapshot(checkout)
        cls.historical_sha = _git(checkout, "rev-parse", "HEAD").stdout.strip()
        (checkout / ".current-release-successor").write_text("successor\n", encoding="utf-8")
        _git(checkout, "add", ".current-release-successor")
        _git(checkout, "commit", "--quiet", "-m", "fixture successor of the evaluated snapshot")
        cls.current_main_sha = _git(checkout, "rev-parse", "HEAD").stdout.strip()
        _git(checkout, "update-ref", "refs/remotes/origin/main", cls.current_main_sha)
        _git(checkout, "checkout", "--quiet", "-b", "fixture-candidate", cls.historical_sha)
        (checkout / ".current-release-candidate").write_text("candidate\n", encoding="utf-8")
        _git(checkout, "add", ".current-release-candidate")
        _git(checkout, "commit", "--quiet", "-m", "fixture candidate absent from trusted main")
        cls.candidate_sha = _git(checkout, "rev-parse", "HEAD").stdout.strip()
        _git(checkout, "checkout", "--quiet", "--detach", cls.current_main_sha)
        cls.checkout = checkout
        cls.index_path = checkout / "reports/completeness-proof-inputs.json"

    @staticmethod
    def _load_module():
        spec = importlib.util.spec_from_file_location("completeness_current_release_rollup", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @classmethod
    def _commit_generated_snapshot(cls, checkout: pathlib.Path) -> None:
        """Commit the snapshot the generator actually produces from named inputs."""
        snapshot = cls.module.build_report(
            root=checkout, input_root=checkout, input_index_path=checkout / "reports/completeness-proof-inputs.json",
        )
        manifest_path = checkout / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for path, raw in (
            (SNAPSHOT_PATH, cls.module.render_json(snapshot)),
            (MARKDOWN_PATH, cls.module.render_markdown(snapshot)),
        ):
            (checkout / path).write_bytes(raw)
            bound = [row for row in manifest["artifacts"] if row.get("path") == path]
            if len(bound) != 1:
                raise AssertionError(f"fixture release manifest must bind exactly one {path}")
            bound[0]["bytes"] = len(raw)
            bound[0]["sha256"] = hashlib.sha256(raw).hexdigest()
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8",
        )
        _git(checkout, "add", SNAPSHOT_PATH, MARKDOWN_PATH, "manifest.json")
        _git(checkout, "commit", "--quiet", "-m", "fixture generated v2 completeness snapshot")

    def _run(self, *args: str, repo: pathlib.Path = ROOT) -> subprocess.CompletedProcess[str]:
        return run_replay(
            ["uv", "run", "--no-project", "--python", "3.12", "--with", "jsonschema", "--with", "PyYAML==6.0.2",
             "python", "-I", "-B", str(SCRIPT), *args],
            cwd=repo, text=True, capture_output=True, env={**os.environ, "UV_OFFLINE": "1"},
        )

    def _checkout(self, sha: str) -> None:
        _git(self.checkout, "checkout", "--quiet", "--detach", sha)

    def _evaluate(self, sha: str) -> dict:
        self._checkout(sha)
        return self.module.evaluate_current_release(
            root=self.checkout, input_root=self.checkout, input_index_path=self.index_path,
            release_source_sha=sha, trusted_main_sha=self.current_main_sha, evaluation_as_of=AS_OF,
        )

    def _assert_not_current(self, evaluation: dict, kind: str) -> None:
        self.assertEqual(evaluation["target_kind"], kind)
        self.assertEqual(evaluation["summary"]["claims"], {"complete": 0, "current": 0, "updated": 0})
        self.assertTrue(evaluation["scopes"])
        for scope in evaluation["scopes"]:
            self.assertEqual(scope["relation"], kind)
            self.assertEqual(scope["claims"], {"complete": False, "current": False, "updated": False})
        self.module.validate_schema(
            evaluation, self.checkout / self.module.CURRENT_EVALUATION_SCHEMA_PATH,
            "current release evaluation",
        )

    def test_cli_rejects_output_outside_manifest(self) -> None:
        result = self._run(
            "--repo-root", str(ROOT), "--evaluate-current-release", "--release-source-sha", "a" * 40,
            "--evaluation-as-of", AS_OF, "--evaluation-output", "reports/evaluation.json", "--check",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside the release manifest", result.stderr)

    def test_cli_rejects_snapshot_require_claim_without_evaluator(self) -> None:
        result = self._run("--repo-root", str(ROOT), "--require-claim", "scope:current", "--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("authenticated current-release evaluation", result.stderr)

    def test_function_rejects_head_trusted_main_mismatch(self) -> None:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        with self.assertRaisesRegex(ValueError, "target or trusted main"):
            self.module.evaluate_current_release(
                root=ROOT, input_root=ROOT, input_index_path=ROOT / "reports/completeness-proof-inputs.json",
                release_source_sha=head, trusted_main_sha="0" * 40, evaluation_as_of=AS_OF,
            )

    def test_function_rejects_borrowed_target_identity(self) -> None:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        with self.assertRaisesRegex(ValueError, "target or trusted main"):
            self.module.evaluate_current_release(
                root=ROOT, input_root=ROOT, input_index_path=ROOT / "reports/completeness-proof-inputs.json",
                release_source_sha="1" * 40, trusted_main_sha=head, evaluation_as_of=AS_OF,
            )

    def test_cli_requires_evaluation_arguments(self) -> None:
        result = self._run("--repo-root", str(ROOT), "--evaluate-current-release", "--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("current evaluation requires", result.stderr)

    def test_checked_out_trusted_main_is_current_main_and_unavailable_without_live_evidence(self) -> None:
        """HEAD equal to fetched origin/main is current, but not a current claim."""
        evaluation = self._evaluate(self.current_main_sha)
        self._assert_not_current(evaluation, "current_main")
        self.assertEqual(evaluation["trusted_main_sha"], self.current_main_sha)
        self.assertEqual(evaluation["target"]["source_sha"], self.current_main_sha)
        self.assertEqual(evaluation["summary"]["statuses"]["unavailable"], len(evaluation["scopes"]))
        self.assertEqual(evaluation["summary"]["statuses"]["applicable"], 0)
        self.assertEqual(evaluation["target_applicability"]["status"], "unavailable")
        for scope in evaluation["scopes"]:
            self.assertEqual(scope["status"], "unavailable")

    def test_ancestor_of_trusted_main_is_historical_without_current_claims(self) -> None:
        """A commit strictly behind fetched origin/main is historical, never current."""
        self.assertEqual(
            _git(self.checkout, "merge-base", "--is-ancestor", self.historical_sha, self.current_main_sha).returncode,
            0,
        )
        evaluation = self._evaluate(self.historical_sha)
        self._assert_not_current(evaluation, "historical")
        self.assertEqual(evaluation["summary"]["statuses"]["historical"], len(evaluation["scopes"]))
        self.assertEqual(evaluation["target_applicability"]["status"], "not_applicable")
        for scope in evaluation["scopes"]:
            self.assertEqual(scope["status"], "historical")

    def test_commit_absent_from_trusted_main_is_candidate_without_current_claims(self) -> None:
        """A commit unreachable from fetched origin/main is a candidate, never current."""
        self.assertEqual(
            _git(
                self.checkout, "merge-base", "--is-ancestor", self.candidate_sha, self.current_main_sha, check=False,
            ).returncode,
            1,
        )
        # Forge local ancestry: ordinary git sees the candidate as a parent of
        # main, but neither evidence admission nor target classification may.
        grafts = self.checkout / ".git/info/grafts"
        grafts.write_text(f"{self.current_main_sha} {self.candidate_sha}\n", encoding="ascii")
        self.addCleanup(grafts.unlink)
        self.assertEqual(
            _git(self.checkout, "merge-base", "--is-ancestor", self.candidate_sha, self.current_main_sha).returncode,
            0,
        )
        with self.assertRaisesRegex(ValueError, "not reachable"):
            self.module.assert_main_ancestor(self.checkout, self.candidate_sha, "fixture grafted candidate")
        evaluation = self._evaluate(self.candidate_sha)
        self._assert_not_current(evaluation, "candidate")
        self.assertEqual(evaluation["summary"]["statuses"]["historical"], len(evaluation["scopes"]))
        self.assertEqual(evaluation["summary"]["statuses"]["unavailable"], 0)
        self.assertEqual(evaluation["target_applicability"]["status"], "not_applicable")

    def _run_current(self, *extra_args: str, source_sha: str | None = None) -> subprocess.CompletedProcess[str]:
        return self._run(
            "--repo-root", str(self.checkout), "--input-root", str(self.checkout),
            "--input-index", str(self.index_path), "--evaluate-current-release",
            "--release-source-sha", source_sha or self.current_main_sha, "--evaluation-as-of", AS_OF,
            "--evaluation-output", EVALUATION_PATH, *extra_args,
        )

    def test_cli_replays_exact_subjects_without_writing_release_files(self) -> None:
        self._checkout(self.current_main_sha)
        output = self.checkout / EVALUATION_PATH
        paths = ("manifest.json", SNAPSHOT_PATH, MARKDOWN_PATH)
        before = {path: ((self.checkout / path).read_bytes(), (self.checkout / path).stat().st_mtime_ns) for path in paths}
        first_raw = None
        for replay in range(2):
            if replay == 1:
                # Blob replacement leaves HEAD, all declared digests, and the
                # checked-out files unchanged; the evaluator must ignore it.
                replacement = self.fixture / "replacement-manifest.json"
                replacement.write_bytes(before["manifest.json"][0] + b"\n")
                original_oid = _git(self.checkout, "rev-parse", "HEAD:manifest.json").stdout.strip()
                replacement_oid = _git(self.checkout, "hash-object", "-w", str(replacement)).stdout.strip()
                _git(self.checkout, "replace", original_oid, replacement_oid)
                self.addCleanup(_git, self.checkout, "replace", "-d", original_oid)
                self.assertEqual(_git(self.checkout, "show", "HEAD:manifest.json").stdout.encode(), replacement.read_bytes())
            result = self._run_current("--write")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            raw = output.read_bytes()
            written = json.loads(raw)
            self._assert_not_current(written, "current_main")
            with self.subTest(replay=replay):
                self.assertEqual(written["target"]["release_manifest"], self.module.artifact("manifest.json", before["manifest.json"][0]))
                registry_bytes = (self.checkout / REGISTRY_PATH).read_bytes()
                self.assertEqual(written["target"]["canonical_registry"], self.module.artifact(REGISTRY_PATH, registry_bytes))
                pointer = _git(self.checkout, "show", f"HEAD:{REGISTRY_PATH}").stdout.encode()
                self.assertTrue(pointer.startswith(b"version https://git-lfs.github.com/spec/v1\n"))
                self.assertNotEqual(written["target"]["canonical_registry"], self.module.artifact(REGISTRY_PATH, pointer))
                operation = _git(self.checkout, "show", f"HEAD:{OPERATION_MANIFEST_PATH}").stdout.encode()
                self.assertEqual(written["target"]["operation_manifest"], self.module.artifact(OPERATION_MANIFEST_PATH, operation))
                self.assertEqual(written["snapshot"], self.module.artifact(SNAPSHOT_PATH, before[SNAPSHOT_PATH][0]))
                self.assertEqual(written["target"]["tree_sha"], _git(self.checkout, "rev-parse", "HEAD^{tree}").stdout.strip())
            if replay == 0:
                first_raw = raw
            else:
                self.assertEqual(raw, first_raw)
        for path in paths:
            self.assertEqual(((self.checkout / path).read_bytes(), (self.checkout / path).stat().st_mtime_ns), before[path])
        self.assertNotIn(EVALUATION_PATH, {row["path"] for row in json.loads(before["manifest.json"][0])["artifacts"]})

    def _last_good(self) -> pathlib.Path:
        output = self.checkout / EVALUATION_PATH
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"last good\n")
        return output

    def test_cli_preserves_last_good_when_snapshot_gate_detects_drift(self) -> None:
        self._checkout(self.current_main_sha)
        output = self._last_good()
        markdown = self.checkout / MARKDOWN_PATH
        original = markdown.read_bytes()
        self.addCleanup(markdown.write_bytes, original)
        markdown.write_bytes(b"drift\n")
        result = self._run_current("--write")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("generated output drift", result.stderr)
        self.assertIn(MARKDOWN_PATH, result.stderr)
        self.assertEqual(markdown.read_bytes(), b"drift\n")
        self.assertEqual(output.read_bytes(), b"last good\n")

    def test_cli_rejects_committed_markdown_digest_drift_before_write(self) -> None:
        self._checkout(self.current_main_sha)
        self.addCleanup(self._checkout, self.current_main_sha)
        output = self._last_good()
        path = self.checkout / "manifest.json"
        manifest = json.loads(path.read_bytes())
        row = next(row for row in manifest["artifacts"] if row["path"] == MARKDOWN_PATH)
        row["sha256"] = "0" * 64
        path.write_bytes(self.module.render_json(manifest))
        _git(self.checkout, "commit", "--quiet", "-m", "fixture wrong Markdown digest", "--", "manifest.json")
        sha = _git(self.checkout, "rev-parse", "HEAD").stdout.strip()
        self.addCleanup(_git, self.checkout, "update-ref", "refs/remotes/origin/main", self.current_main_sha)
        _git(self.checkout, "update-ref", "refs/remotes/origin/main", sha)
        result = self._run_current("--write", source_sha=sha)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("exact snapshot Markdown identity", result.stderr)
        self.assertEqual(output.read_bytes(), b"last good\n")

    def test_cli_rejects_a_rebuilt_working_snapshot_at_a_different_epoch(self) -> None:
        self._checkout(self.current_main_sha)
        output = self._last_good()
        alternate_as_of = "2026-10-05T00:00:00Z"
        for relative in (SNAPSHOT_PATH, MARKDOWN_PATH):
            path = self.checkout / relative
            self.addCleanup(path.write_bytes, path.read_bytes())
        regenerated = self._run(
            "--repo-root", str(self.checkout), "--as-of", alternate_as_of, "--write",
        )
        self.assertEqual(regenerated.returncode, 0, regenerated.stdout + regenerated.stderr)
        working_snapshot = (self.checkout / SNAPSHOT_PATH).read_bytes()
        self.assertEqual(json.loads(working_snapshot)["evaluation_epoch"], alternate_as_of)
        result = self._run_current("--as-of", alternate_as_of, "--write")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("verified release snapshot JSON differs from the evaluated committed snapshot", result.stderr)
        self.assertEqual((self.checkout / SNAPSHOT_PATH).read_bytes(), working_snapshot)
        self.assertEqual(output.read_bytes(), b"last good\n")

    def test_cli_blocks_all_release_claims_and_preserves_last_good(self) -> None:
        self._checkout(self.current_main_sha)
        output = self._last_good()
        scope = "data-go-kr.api-operations"
        result = self._run_current(
            "--write", "--require-claim", f"{scope}:complete",
            "--require-claim", f"{scope}:current", "--require-claim", f"{scope}:updated",
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for claim in ("complete", "current", "updated"):
            self.assertIn(f"{scope}:{claim}:blocked:current_release_evaluation_evidence_unavailable", result.stderr)
        self.assertEqual(output.read_bytes(), b"last good\n")

    def test_evaluator_rejects_committed_manifest_drift_and_malformed_rows(self) -> None:
        self._checkout(self.current_main_sha)
        path = self.checkout / "manifest.json"
        original = path.read_bytes()
        cases = [
            ("malformed JSON", b"not JSON\n", "Expecting value"),
            ("duplicate member", original.replace(b'"artifacts":', b'"artifacts": [], "artifacts":', 1), "duplicate JSON member"),
        ]
        for label, name, message in (
            ("registry", REGISTRY_PATH, "same payload"),
            ("operation manifest", OPERATION_MANIFEST_PATH, "exact operation manifest identity"),
            ("snapshot", SNAPSHOT_PATH, "exact snapshot identity"),
        ):
            manifest = json.loads(original)
            next(row for row in manifest["artifacts"] if row["path"] == name)["sha256"] = "0" * 64
            cases.append((label, self.module.render_json(manifest), message))
        manifest = json.loads(original)
        snapshot_row = next(row for row in manifest["artifacts"] if row["path"] == SNAPSHOT_PATH)
        snapshot_row["schema"] = snapshot_row["schema"].replace(".v2.", ".v1.")
        cases.append(("snapshot row schema swapped to v1", self.module.render_json(manifest), "exact snapshot schema"))
        manifest = json.loads(original)
        manifest["artifacts"].append(manifest["artifacts"][0])
        manifest["artifact_count"] += 1
        cases.append(("duplicate path", self.module.render_json(manifest), "duplicate or malformed artifact identity"))
        self.addCleanup(self._checkout, self.current_main_sha)
        for label, raw, message in cases:
            with self.subTest(label=label):
                self._checkout(self.current_main_sha)
                path.write_bytes(raw)
                _git(self.checkout, "add", "manifest.json")
                _git(self.checkout, "commit", "--quiet", "-m", f"fixture drift: {label}")
                sha = _git(self.checkout, "rev-parse", "HEAD").stdout.strip()
                with self.assertRaisesRegex(ValueError, message):
                    self._evaluate(sha)

    def test_evaluator_rejects_swapped_manifest_version_and_schema(self) -> None:
        self._checkout(self.current_main_sha)
        manifest_path = self.checkout / "manifest.json"
        schema_path = self.checkout / RELEASE_MANIFEST_SCHEMA
        manifest = json.loads(manifest_path.read_bytes())
        schema = json.loads(schema_path.read_bytes())
        schema_v2 = schema["$id"].replace(".v1.", ".v2.")
        self.addCleanup(self._checkout, self.current_main_sha)
        for label, version, schema_id, const, message in (
            ("v2 document and matching schema", "v2", schema_v2, "v2", "schema_version must be"),
            ("swapped schema ID", "v1", schema_v2, "v1", "schema ID must be"),
            ("swapped schema rule", "v1", schema["$id"], "v2", "schema must declare version"),
        ):
            with self.subTest(label=label):
                self._checkout(self.current_main_sha)
                manifest["schema_version"] = f"datapan.release-manifest.{version}"
                schema["$id"] = schema_id
                schema["properties"]["schema_version"]["const"] = f"datapan.release-manifest.{const}"
                manifest_path.write_bytes(self.module.render_json(manifest))
                schema_path.write_bytes(self.module.render_json(schema))
                _git(self.checkout, "add", "manifest.json", RELEASE_MANIFEST_SCHEMA)
                _git(self.checkout, "commit", "--quiet", "-m", f"fixture {label}")
                sha = _git(self.checkout, "rev-parse", "HEAD").stdout.strip()
                with self.assertRaisesRegex(ValueError, message):
                    self._evaluate(sha)

    def test_require_claim_rejects_true_but_inapplicable_row_without_proof_state(self) -> None:
        scope = "data-go-kr.api-operations"
        evaluation = {
            "schema_version": self.module.CURRENT_EVALUATION_SCHEMA_VERSION,
            "target_kind": "current_main",
            "target_applicability": {"status": "current"},
            "scopes": [{
                "scope_id": scope, "relation": "current_main", "status": "unavailable",
                "claims": {"complete": True}, "missing_evidence": [],
            }],
        }
        with self.assertRaisesRegex(ValueError, f"{scope}:complete:blocked:unavailable"):
            self.module.require_claims(evaluation, [f"{scope}:complete"])


if __name__ == "__main__":
    unittest.main()
