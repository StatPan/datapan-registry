import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/precheck-catalogue-full-diff.py"
SPEC = importlib.util.spec_from_file_location("precheck_catalogue_full_diff", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
preflight = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preflight)

# Public contract fixture, independent of the validator's expected declaration.
DECLARATION = {
    "schema_version": "datapan.data-go-kr-catalog-pagination.v1",
    "registry_revision": "dce8f2c73008fea5500e9604a2a6b39db13aa659",
    "target_list": "reports/data-go-kr/runtime-candidates.json",
    "target_list_sha256": "e2596134b3d79a9c3364280cac2b40ed1f3849644b215e24d7ed293bb053318e",
    "target_id": "data-go-kr-open-data-list",
    "scope": {"filters": {}, "active_only": False},
    "pagination": {"first_page": 1, "per_page": 100, "max_pages_per_pass": 400},
    "bounds": {
        "max_requests_total": 800,
        "max_records_total": 80000,
        "max_response_bytes": 1048576,
        "max_response_bytes_total": 134217728,
        "min_request_interval_seconds": 1,
        "request_timeout_seconds": 5,
        "collection_timeout_seconds": 1200,
    },
}


class CatalogueFullDiffPrecheckTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.declaration = self.root / "declaration.json"
        self.write_declaration(DECLARATION)
        self.source = b'{"fixture":1}\n'
        digest = hashlib.sha256(self.source).hexdigest()
        self.pointer = (
            f"version https://git-lfs.github.com/spec/v1\noid sha256:{digest}\nsize {len(self.source)}\n"
        ).encode()
        self.manifest = {
            "source_registry": preflight.SOURCE,
            "artifacts": [{"path": preflight.SOURCE, "bytes": len(self.source), "sha256": digest}],
        }
        self.target = b"synthetic target fixture"
        self.policy = b'{"policy":"fixture"}\n'
        self.blobs = {
            preflight.MANIFEST: json.dumps(self.manifest).encode(),
            preflight.SOURCE: self.pointer,
            preflight.POLICY: self.policy,
            preflight.TARGET_LIST: self.target,
        }
        for relative, raw in (
            (preflight.MANIFEST, self.blobs[preflight.MANIFEST]),
            (preflight.SOURCE, self.source), (preflight.POLICY, self.policy),
        ):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)

    def write_declaration(self, value):
        self.declaration.write_text(json.dumps(value), encoding="utf-8")

    def git_object(self, kind, name):
        rev = DECLARATION["registry_revision"]
        if kind == "-t":
            self.assertEqual(name, rev)
            return b"commit\n"
        self.assertEqual(kind, "blob")
        self.assertTrue(name.startswith(rev + ":"))
        return self.blobs[name.split(":", 1)[1]]

    def precheck(self):
        with (patch.object(preflight, "git_object", self.git_object),
              patch.object(preflight, "TARGET_DIGEST", hashlib.sha256(self.target).hexdigest())):
            preflight.precheck(self.root, DECLARATION["registry_revision"], self.declaration)

    def test_matching_frozen_binding_with_materialized_source(self):
        self.precheck()

    def test_explicit_revision_must_match_approved_commit_before_reading_inputs(self):
        with patch.object(preflight, "git_object") as git:
            for revision in ("HEAD", "origin/main", "dce8f2c7", "a" * 40):
                with self.subTest(revision=revision), self.assertRaisesRegex(ValueError, "exact approved"):
                    preflight.precheck(self.root, revision, self.declaration)
            git.assert_not_called()

    def test_requires_exact_raw_manifest_and_policy_bytes(self):
        for relative, label in ((preflight.MANIFEST, "manifest"), (preflight.POLICY, "admission policy")):
            with self.subTest(relative=relative):
                path = self.root / relative
                original = path.read_bytes()
                path.write_bytes(original + b" ")
                with self.assertRaisesRegex(ValueError, label):
                    self.precheck()
                path.write_bytes(original)

    def test_requires_actual_source_not_an_lfs_pointer_or_same_size_tampering(self):
        for raw, message in ((self.pointer, "source size"), (self.source.replace(b"1", b"2"), "source digest")):
            with self.subTest(message=message):
                (self.root / preflight.SOURCE).write_bytes(raw)
                with self.assertRaisesRegex(ValueError, message):
                    self.precheck()

    def test_requires_manifest_source_entry_to_agree_with_lfs(self):
        self.manifest["artifacts"][0]["sha256"] = "0" * 64
        raw = json.dumps(self.manifest).encode()
        self.blobs[preflight.MANIFEST] = raw
        (self.root / preflight.MANIFEST).write_bytes(raw)
        with self.assertRaisesRegex(ValueError, "entry does not match"):
            self.precheck()

    def test_requires_committed_target_binding(self):
        self.blobs[preflight.TARGET_LIST] += b" changed"
        with self.assertRaisesRegex(ValueError, "committed target list"):
            self.precheck()

    def test_missing_or_symlinked_fixed_files_fail(self):
        source = self.root / preflight.SOURCE
        source.rename(self.root / "replacement")
        with self.assertRaisesRegex(ValueError, "materialized source is not readable"):
            self.precheck()
        source.symlink_to(self.root / "replacement")
        with self.assertRaisesRegex(ValueError, "materialized source is not readable"):
            self.precheck()

    def test_sample_is_rejected_even_if_claimed_successful(self):
        sample = {
            "schema_version": "datapan.data-go-kr-catalog-page-bootstrap.v1",
            "outcome": "observed", "catalog_admission_eligible": True,
            "scope": {"target_id": "data-go-kr-open-data-list", "page": 1, "per_page": 5},
            "target_list_sha256": DECLARATION["target_list_sha256"],
            "registry_revision": DECLARATION["registry_revision"],
        }
        self.write_declaration(sample)
        with self.assertRaisesRegex(ValueError, "page-bootstrap samples"):
            self.precheck()
        self.write_declaration({**DECLARATION, "scope": sample["scope"], "outcome": "no_change"})
        with self.assertRaisesRegex(ValueError, "full, unfiltered"):
            self.precheck()

    def test_partial_invalid_or_retargeted_contracts_do_not_reach_git(self):
        variants = [
            {}, {k: v for k, v in DECLARATION.items() if k != "scope"},
            {**DECLARATION, "scope": {"filters": {"category": "A"}, "active_only": False}},
            {**DECLARATION, "scope": {"filters": {}, "active_only": True}},
            {**DECLARATION, "scope": {"filters": {}, "active_only": 0}},
            {**DECLARATION, "target_id": "other"}, {**DECLARATION, "target_list_sha256": "0" * 64},
            {**DECLARATION, "target_list": "https://example.invalid/targets"},
            {**DECLARATION, "endpoint": "https://example.invalid/"},
            {**DECLARATION, "registry_revision": "dce8f2c7"},
            {**DECLARATION, "coverage": "global"},
            {**DECLARATION, "outcome": "partial", "count": 40000, "sha256": "a" * 64},
        ]
        for field, value in (("first_page", 2), ("first_page", True), ("first_page", 1.0),
                             ("per_page", 5), ("max_pages_per_pass", 1)):
            altered = copy.deepcopy(DECLARATION)
            altered["pagination"][field] = value
            variants.append(altered)
        with patch.object(preflight, "git_object") as git:
            for i, declaration in enumerate(variants):
                self.write_declaration(declaration)
                with self.subTest(variant=i), self.assertRaisesRegex(ValueError, "full, unfiltered"):
                    preflight.precheck(self.root, DECLARATION["registry_revision"], self.declaration)
            git.assert_not_called()

    def test_malformed_or_ambiguous_declaration_fails_without_echoing_it(self):
        for raw in (b'{"marker":"DO_NOT_ECHO",', b'{"scope":1,"scope":2}', b'\xff', b'[]'):
            self.declaration.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "unambiguous UTF-8 JSON") as error:
                self.precheck()
            self.assertNotIn("DO_NOT_ECHO", str(error.exception))

    def test_offline_git_invocation_denies_transports_and_does_not_echo_errors(self):
        with patch.object(preflight.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "git")) as run:
            with self.assertRaisesRegex(ValueError, "unavailable locally"):
                preflight.git_object("-t", DECLARATION["registry_revision"])
        self.assertIn("--no-replace-objects", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["env"]["GIT_ALLOW_PROTOCOL"], "")
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_cli_requires_a_declaration_and_has_no_endpoint_option(self):
        for extra in ([], ["--declaration", str(self.declaration), "--endpoint", "https://example.invalid/"]):
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--candidate-root", str(self.root),
                 "--registry-revision", DECLARATION["registry_revision"], *extra],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
