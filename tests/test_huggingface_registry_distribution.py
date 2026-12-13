import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import pathlib
import tempfile
import textwrap
from datetime import datetime, timezone
import unittest
from unittest import mock

import jsonschema


MODULE_PATH = pathlib.Path(__file__).parents[1] / "scripts" / "huggingface_registry_distribution.py"
SPEC = importlib.util.spec_from_file_location("hf_distribution", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class HuggingFaceRegistryDistributionTest(unittest.TestCase):
    def test_workflow_validates_main_changes_but_publishes_only_by_explicit_dispatch(self):
        workflow_path = (
            pathlib.Path(__file__).parents[1]
            / ".github"
            / "workflows"
            / "huggingface-distribution.yml"
        )
        workflow = workflow_path.read_text(encoding="utf-8")
        self.assertIn("  push:\n    branches:\n      - main\n    paths:", workflow)
        self.assertIn('      - "data/**"', workflow)
        self.assertIn('      - "manifest.json"', workflow)
        self.assertIn('      - "reports/**"', workflow)
        self.assertIn("|| 'publication' }}", workflow)
        self.assertIn("  cancel-in-progress: false", workflow)
        self.assertIn("workflow_sha:\n        description:", workflow)
        self.assertIn("source_sha:\n        description:", workflow)
        self.assertIn('test "$WORKFLOW_SHA" = "${GITHUB_SHA}"', workflow)
        self.assertIn("--source-sha \"$SOURCE_SHA\"", workflow)
        self.assertIn("git checkout --detach \"$SOURCE_SHA\"", workflow)
        self.assertIn(".datapan/hf-source-binding.json", workflow)
        self.assertIn("datapan.registry-publication-receipt.v1", workflow)
        self.assertNotIn(".datapan/hf-publication.json\n            .datapan/hf-public-verification.json", workflow)
        publish_condition = "if: github.event_name == 'workflow_dispatch' && inputs.publish"
        self.assertEqual(workflow.count(publish_condition), 2)
        self.assertIn(
            "if: always() && github.event_name == 'workflow_dispatch' && inputs.publish",
            workflow,
        )
        self.assertIn("--expected-revision", workflow)
        self.assertIn(".datapan/hf-publication.json", workflow)
        self.assertNotIn("if: github.event_name == 'push' ||", workflow)
        self.assertNotIn("github.event_name == 'pull_request' && inputs.publish", workflow)

    def test_readback_uses_workflow_revision_and_preserves_ack_artifact(self):
        workflow = (MODULE_PATH.parents[1] / ".github/workflows/huggingface-distribution.yml").read_text()
        checkout = workflow.index('git checkout --detach "$SOURCE_SHA"')
        for path in ("scripts/huggingface_registry_distribution.py", "schemas/datapan.post-publication-admission.v1.schema.json"):
            self.assertLess(workflow.index(f'git show "$WORKFLOW_SHA:{path}"'), checkout)
        readback = workflow.split("id: anonymous-readback", 1)[1].split("      - name:", 1)[0]
        self.assertIn('python -I "$trusted/verify.py" verify-remote', readback)
        self.assertNotIn("scripts/huggingface_registry_distribution.py", readback)
        self.assertIn('HF_TOKEN: ""', readback)
        self.assertNotIn("secrets.", readback)
        receipt_upload = workflow.split("name: huggingface-registry-publication-receipts", 1)[1]
        self.assertEqual(receipt_upload.split("path: |", 1)[1].split("if-no-files-found:", 1)[0].split(), [
            ".datapan/hf-source-binding.json", ".datapan/hf-publication-receipt.json",
        ])
        self.assertIn("name: huggingface-registry-anonymous-verification", workflow)

    def test_workflow_classifies_readback_and_sidecar_exit_statuses(self):
        workflow_path = MODULE_PATH.parents[1] / ".github/workflows/huggingface-distribution.yml"
        workflow = workflow_path.read_text()
        readback = workflow.split("id: anonymous-readback", 1)[1].split("      - name:", 1)[0]
        body = textwrap.dedent(readback.split("run: |\n", 1)[1])
        sidecar = workflow.split("- name: Upload redacted anonymous verification sidecar", 1)[1]
        self.assertIn("if: steps.anonymous-readback.outputs.sidecar_ready == 'true'", sidecar)
        for verifier_code, step_code in ((0, 0), (3, 0), (1, 1), (2, 2)):
            with self.subTest(verifier_code=verifier_code), tempfile.TemporaryDirectory() as raw:
                root = pathlib.Path(raw)
                (root / ".datapan").mkdir()
                output = root / "github-output"
                # Run only the workflow shell branch, never GitHub Actions or the network verifier.
                stubs = (f'python() {{ echo verification; return {verifier_code}; }}\n'
                         'jq() { echo test-revision; }\n')
                proc = subprocess.run(["bash", "-e", "-o", "pipefail"], input=stubs + body, text=True,
                                      capture_output=True, cwd=root,
                                      env={**os.environ, "RUNNER_TEMP": raw, "GITHUB_OUTPUT": str(output)})
                self.assertEqual(proc.returncode, step_code, proc.stderr)
                self.assertEqual((root / ".datapan/hf-public-verification.json").exists(), step_code == 0)
                self.assertEqual(output.exists(), verifier_code == 0)
                if output.exists():
                    self.assertEqual(output.read_text(), "sidecar_ready=true\n")

    def fixture(self, root: pathlib.Path) -> pathlib.Path:
        data = root / "data" / "registry.json"
        report = root / "reports" / "readiness.json"
        data.parent.mkdir(parents=True)
        report.parent.mkdir(parents=True)
        data.write_text('[{"id":"one"}]\n', encoding="utf-8")
        report.write_text('{"ready":true}\n', encoding="utf-8")
        records = [
            MODULE.artifact(data, "data/registry.json", "registry"),
            MODULE.artifact(report, "reports/readiness.json", "release_readiness"),
        ]
        manifest = root / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "schema_version": "datapan.release-manifest.v1",
                    "generated_at": "2026-07-11T00:00:00Z",
                    "artifacts": records,
                }
            ),
            encoding="utf-8",
        )
        return manifest

    def test_stage_and_finalize_bind_immutable_payload(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            manifest = self.fixture(root)
            stage_dir = root / "stage"
            index = MODULE.stage(manifest, stage_dir, [])
            self.assertEqual(index["artifact_count"], 2)
            revision = "a" * 40
            pointer = MODULE.finalize(stage_dir, "StatPan/datapan-registry", revision)
            schema_path = pathlib.Path(__file__).parents[1] / "schemas" / "datapan.huggingface-distribution.v1.schema.json"
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(pointer)
            self.assertEqual(pointer["dataset"]["revision"], revision)
            self.assertEqual(pointer["artifact_count"], 2)
            self.assertTrue((stage_dir / MODULE.POINTER_PATH).is_file())

    def test_stage_rejects_tampered_manifest_artifact(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            manifest = self.fixture(root)
            (root / "data" / "registry.json").write_text("tampered\n", encoding="utf-8")
            with self.assertRaisesRegex(MODULE.DistributionError, "byte mismatch|SHA-256 mismatch"):
                MODULE.stage(manifest, root / "stage", [])

    def test_stage_rejects_missing_extra_receipt(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            manifest = self.fixture(root)
            with self.assertRaisesRegex(MODULE.DistributionError, "artifact is missing"):
                MODULE.stage(
                    manifest,
                    root / "stage",
                    ["reports/latest-release-readiness.json=missing-readiness.json"],
                )

    def test_finalize_rejects_missing_immutable_revision(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            stage_dir = root / "stage"
            MODULE.stage(self.fixture(root), stage_dir, [])
            with self.assertRaisesRegex(MODULE.DistributionError, "full immutable commit SHA"):
                MODULE.finalize(stage_dir, "StatPan/datapan-registry", "main")

    def test_finalize_rechecks_staged_artifacts(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            stage_dir = root / "stage"
            MODULE.stage(self.fixture(root), stage_dir, [])
            (stage_dir / "data" / "registry.json").write_text("tampered\n", encoding="utf-8")
            with self.assertRaisesRegex(MODULE.DistributionError, "byte mismatch|SHA-256 mismatch"):
                MODULE.finalize(stage_dir, "StatPan/datapan-registry", "b" * 40)

    def test_publish_requires_token_before_importing_client(self):
        with self.assertRaisesRegex(MODULE.DistributionError, "HF_TOKEN"):
            MODULE.publish(pathlib.Path("unused"), "StatPan/datapan-registry", "")

    def test_remote_pointer_requires_real_immutable_revision_and_exact_artifacts(self):
        pointer = {
            "schema_version": MODULE.SCHEMA_VERSION,
            "dataset": {"id": "StatPan/datapan-registry", "revision": "a" * 40},
            "release_manifest": {"path": "manifest.json", "bytes": 1, "sha256": "b" * 64},
            "artifact_count": 1,
            "artifacts": [
                {"path": "schemas/diagnostic.json", "kind": "schema", "bytes": 1, "sha256": "c" * 64}
            ],
        }
        dataset, revision, records = MODULE.validate_remote_pointer(
            pointer, "a" * 40, [f"schemas/diagnostic.json={'c' * 64}"]
        )
        self.assertEqual(dataset, "StatPan/datapan-registry")
        self.assertEqual(revision, "a" * 40)
        self.assertEqual(len(records), 2)

        pointer["dataset"]["revision"] = "0" * 40
        with self.assertRaisesRegex(MODULE.DistributionError, "nonzero immutable revision"):
            MODULE.validate_remote_pointer(pointer, None, [])

    def test_remote_pointer_rejects_missing_or_changed_required_artifact(self):
        pointer = {
            "schema_version": MODULE.SCHEMA_VERSION,
            "dataset": {"id": "StatPan/datapan-registry", "revision": "a" * 40},
            "release_manifest": {"path": "manifest.json", "bytes": 1, "sha256": "b" * 64},
            "artifact_count": 0,
            "artifacts": [],
        }
        with self.assertRaisesRegex(MODULE.DistributionError, "required distribution artifact is missing"):
            MODULE.validate_remote_pointer(pointer, None, [f"schemas/diagnostic.json={'c' * 64}"])

    def test_publication_checks_immutable_payload_before_advancing_pointer(self):
        from types import SimpleNamespace

        api = mock.Mock()
        revision = "a" * 40
        api.upload_folder.return_value.oid = revision
        fake_hub = SimpleNamespace(HfApi=mock.Mock(return_value=api))
        with mock.patch.dict("sys.modules", huggingface_hub=fake_hub), \
                mock.patch.object(MODULE, "finalize", return_value={"artifact_count": 1}), \
                mock.patch.object(MODULE, "verify_payload", side_effect=MODULE.DistributionError("read-back failed")):
            with self.assertRaisesRegex(MODULE.DistributionError, "read-back failed"):
                MODULE.publish(pathlib.Path("stage"), MODULE.DEFAULT_DATASET, "test-token")
            api.upload_file.assert_not_called()
        with mock.patch.dict("sys.modules", huggingface_hub=fake_hub), \
                mock.patch.object(MODULE, "finalize", return_value={"artifact_count": 1}), \
                mock.patch.object(MODULE, "verify_payload") as verify:
            MODULE.publish(pathlib.Path("stage"), MODULE.DEFAULT_DATASET, "test-token")
            verify.assert_called_once_with({"artifact_count": 1}, revision, [])
            self.assertEqual(api.upload_file.call_args.kwargs["parent_commit"], revision)

    def test_readback_rejects_stable_pointer_mismatch_and_restores_by_cas(self):
        from types import SimpleNamespace

        revision = "a" * 40
        payload = "b" * 40
        older = "c" * 40
        restored = "d" * 40
        dataset = MODULE.DEFAULT_DATASET
        pointer = {"schema_version": MODULE.SCHEMA_VERSION, "dataset": {"id": dataset, "revision": older},
                   "release_manifest": {"path": "manifest.json"}, "artifact_count": 0, "artifacts": []}
        last_good = json.dumps(pointer).encode()
        changed = json.dumps({**pointer, "dataset": {"id": dataset, "revision": payload}}).encode()
        stable_url = MODULE.resolve_url(dataset, "main", MODULE.POINTER_PATH)

        def read(url, destination):
            destination.write_bytes(changed if url == MODULE.resolve_url(dataset, revision, MODULE.POINTER_PATH) else last_good)

        api = mock.Mock()
        api.upload_file.return_value.oid = restored
        fake_hub = SimpleNamespace(HfApi=mock.Mock(return_value=api))
        with mock.patch.object(MODULE, "download", side_effect=read), \
                mock.patch.dict("sys.modules", huggingface_hub=fake_hub), tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(MODULE.DistributionError, "differs from the immutable"):
                MODULE.verify_remote(stable_url, payload, expected_pointer_revision=revision)
            prior = pathlib.Path(directory) / "last-good.json"
            prior.write_bytes(last_good)
            self.assertEqual(MODULE.restore_pointer(prior, {"status": "published", "dataset": dataset,
                             "pointer_revision": revision}, "test-token")["pointer_revision"], restored)
            self.assertEqual(api.upload_file.call_args.kwargs["parent_commit"], revision)

    def test_verify_remote_downloads_and_verifies_manifest_required_artifact_and_revision(self):
        manifest_bytes = b'{"schema_version":"datapan.release-manifest.v1"}\n'
        diagnostic_bytes = b'{"schema_version":"datapan.diagnostic-envelope.v1"}\n'
        manifest_sha = MODULE.hashlib.sha256(manifest_bytes).hexdigest()
        diagnostic_sha = MODULE.hashlib.sha256(diagnostic_bytes).hexdigest()
        revision = "d" * 40
        pointer_url = "https://example.test/release/distribution-manifest.json"
        pointer = {
            "schema_version": MODULE.SCHEMA_VERSION,
            "dataset": {"id": "StatPan/datapan-registry", "revision": revision},
            "release_manifest": {
                "path": "manifest.json",
                "kind": "release_manifest",
                "bytes": len(manifest_bytes),
                "sha256": manifest_sha,
            },
            "artifact_count": 1,
            "artifacts": [
                {
                    "path": "schemas/datapan.diagnostic-envelope.v1.schema.json",
                    "kind": "schema",
                    "bytes": len(diagnostic_bytes),
                    "sha256": diagnostic_sha,
                }
            ],
        }
        downloaded = []

        def fake_download(url, destination):
            downloaded.append(url)
            if url == pointer_url:
                destination.write_text(json.dumps(pointer), encoding="utf-8")
            elif url == MODULE.resolve_url("StatPan/datapan-registry", revision, "manifest.json"):
                destination.write_bytes(manifest_bytes)
            elif url == MODULE.resolve_url(
                "StatPan/datapan-registry",
                revision,
                "schemas/datapan.diagnostic-envelope.v1.schema.json",
            ):
                destination.write_bytes(diagnostic_bytes)
            else:
                self.fail(f"unexpected download: {url}")

        required = [
            f"manifest.json={manifest_sha}",
            f"schemas/datapan.diagnostic-envelope.v1.schema.json={diagnostic_sha}",
        ]
        with mock.patch.object(MODULE, "download", side_effect=fake_download):
            receipt = MODULE.verify_remote(pointer_url, revision, required)

        self.assertEqual(
            receipt,
            {
                "status": "verified",
                "dataset": "StatPan/datapan-registry",
                "revision": revision,
                "artifacts": 1,
                "release_manifest": "verified",
            },
        )
        self.assertEqual(
            downloaded,
            [
                pointer_url,
                MODULE.resolve_url("StatPan/datapan-registry", revision, "manifest.json"),
                MODULE.resolve_url(
                    "StatPan/datapan-registry",
                    revision,
                    "schemas/datapan.diagnostic-envelope.v1.schema.json",
                ),
            ],
        )

    def test_verify_remote_rejects_tampered_release_manifest_download(self):
        manifest_bytes = b"expected manifest\n"
        revision = "e" * 40
        pointer_url = "https://example.test/release/distribution-manifest.json"
        pointer = {
            "schema_version": MODULE.SCHEMA_VERSION,
            "dataset": {"id": "StatPan/datapan-registry", "revision": revision},
            "release_manifest": {
                "path": "manifest.json",
                "kind": "release_manifest",
                "bytes": len(manifest_bytes),
                "sha256": MODULE.hashlib.sha256(manifest_bytes).hexdigest(),
            },
            "artifact_count": 0,
            "artifacts": [],
        }

        def fake_download(url, destination):
            if url == pointer_url:
                destination.write_text(json.dumps(pointer), encoding="utf-8")
            else:
                destination.write_bytes(b"tampered\n")

        with mock.patch.object(MODULE, "download", side_effect=fake_download):
            with self.assertRaisesRegex(MODULE.DistributionError, "byte mismatch|SHA-256 mismatch"):
                MODULE.verify_remote(pointer_url, revision, [])


    def test_anonymous_sidecar_binds_full_readback_and_fails_closed(self):
        def digest(value):
            return hashlib.sha256(value).hexdigest()

        dataset = MODULE.DEFAULT_DATASET
        payload_revision, pointer_revision, source_revision = "a" * 40, "b" * 40, "c" * 40
        registry_content = b'{"registry": true}\n'
        policy_content = b'{"policy": true}\n'
        extra_content = b"artifact\n"
        extra = {"path": "release/extra.json", "bytes": len(extra_content), "sha256": digest(extra_content)}
        schema_path = MODULE_PATH.parents[1] / "schemas/datapan.post-publication-admission.v1.schema.json"

        for problem, exit_code in (
            (None, 0), ("stable bytes differ", 1), ("payload is corrupt", 1),
            ("different source manifest bytes", MODULE.SIDECAR_ERROR),
            ("registry missing", MODULE.SIDECAR_ERROR), ("policy missing", MODULE.SIDECAR_ERROR),
            ("alternate registry path", MODULE.SIDECAR_ERROR), ("invalid source kind", MODULE.SIDECAR_ERROR),
            ("invalid remote kind", MODULE.SIDECAR_ERROR), ("malformed schema ref", MODULE.SIDECAR_ERROR),
            ("malformed schema defs", MODULE.SIDECAR_ERROR), ("stale directory", MODULE.SIDECAR_ERROR),
            ("stale directory and corrupt payload", 1),
        ):
            with self.subTest(problem=problem), tempfile.TemporaryDirectory() as raw:
                root = pathlib.Path(raw)
                sidecar_path = root / "sidecar.json"
                stale_directory = problem in {"stale directory", "stale directory and corrupt payload"}
                if stale_directory:
                    sidecar_path.mkdir()  # unlink() fails even for a privileged test runner.
                else:
                    sidecar_path.write_text("stale evidence")
                registry = {
                    "path": "data/alternate.json" if problem == "alternate registry path" else "data/data-go-kr.registry.json",
                    "kind": "report" if problem == "invalid source kind" else "registry",
                    "bytes": len(registry_content), "sha256": digest(registry_content),
                }
                source_manifest = json.dumps({"source_registry": registry["path"], "artifacts": [registry]}).encode() + b"\n"
                admission_schema_path = schema_path
                if problem in {"malformed schema ref", "malformed schema defs"}:
                    broken = json.loads(schema_path.read_text())
                    if problem == "malformed schema ref":
                        broken["$defs"]["anonymousVerification"]["properties"]["binding"]["$ref"] = "#/$defs/absent"
                    else:
                        broken["$defs"] = []
                    admission_schema_path = root / "bad-schema.json"
                    admission_schema_path.write_text(json.dumps(broken))
                source_binding = root / "source-binding.json"
                source_binding.write_text(json.dumps({"repository": dataset, "status": "bound", "source_sha": source_revision,
                                                     "manifest_sha256": digest(source_manifest), "redacted_field": "not emitted"}))
                payload_manifest = source_manifest + (b"\n" if problem == "different source manifest bytes" else b"")
                remote_registry = {**registry, "kind": "report"} if problem == "invalid remote kind" else registry
                items = [extra] if problem == "registry missing" else [remote_registry, extra]
                pointer = {
                    "schema_version": MODULE.SCHEMA_VERSION, "dataset": {"id": dataset, "revision": payload_revision},
                    "release_manifest": {"path": "manifest.json", "bytes": len(payload_manifest), "sha256": digest(payload_manifest)},
                    "artifact_count": len(items), "artifacts": items,
                }
                pointer_bytes = (json.dumps(pointer, indent=4) + "\n").encode()
                resolve = MODULE.resolve_url
                remote = {
                    resolve(dataset, "main", MODULE.POINTER_PATH): pointer_bytes,
                    resolve(dataset, pointer_revision, MODULE.POINTER_PATH): pointer_bytes + (b"\n" if problem == "stable bytes differ" else b""),
                    resolve(dataset, payload_revision, "manifest.json"): payload_manifest,
                    resolve(dataset, payload_revision, registry["path"]): registry_content,
                    resolve(dataset, payload_revision, extra["path"]): b"wrong\n" if problem in {"payload is corrupt", "stale directory and corrupt payload"} else extra_content,
                }

                def read(url, destination):
                    self.assertEqual(sidecar_path.exists(), stale_directory, "sidecar emitted before full readback")
                    destination.write_bytes(remote[url])

                def source_blob(revision, path):
                    self.assertEqual(revision, source_revision)
                    if path == "manifest.json":
                        return source_manifest
                    self.assertEqual(path, "policy/release-receipt-admission.json")
                    if problem == "policy missing":
                        raise MODULE.DistributionError("policy blob missing")
                    return policy_content

                argv = ["verify.py", "verify-remote", "--expected-revision", payload_revision,
                        "--expected-pointer-revision", pointer_revision, "--source-binding", str(source_binding),
                        "--admission-schema", str(admission_schema_path), "--anonymous-sidecar", str(sidecar_path)]
                before = datetime.now(timezone.utc)
                with (mock.patch("sys.argv", argv), mock.patch.object(MODULE, "download", side_effect=read) as download,
                      mock.patch.object(MODULE, "source_blob", side_effect=source_blob),
                      contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO())):
                    self.assertEqual(MODULE.main(), exit_code)
                if exit_code != 1:
                    self.assertEqual(json.loads(stdout.getvalue()), {"status": "verified", "dataset": dataset,
                                     "revision": payload_revision, "artifacts": len(items), "release_manifest": "verified"})
                if problem:
                    self.assertEqual(sidecar_path.exists(), stale_directory)
                    if stale_directory:
                        self.assertTrue(sidecar_path.is_dir())
                        self.assertEqual([call.args[0] for call in download.call_args_list], list(remote))
                    continue
                self.assertEqual([call.args[0] for call in download.call_args_list], list(remote))
                evidence = json.loads(sidecar_path.read_bytes())
                schema = json.loads(schema_path.read_bytes())
                jsonschema.Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/anonymousVerification"}).validate(evidence)
                timestamp = evidence["verified_at"]
                self.assertTrue(timestamp.endswith("Z"))
                self.assertLessEqual(before, datetime.fromisoformat(timestamp))
                self.assertLessEqual(datetime.fromisoformat(timestamp), datetime.now(timezone.utc))
                self.assertEqual(evidence["binding"], {
                    "dataset": dataset, "pointer_path": MODULE.POINTER_PATH, "pointer_sha256": digest(pointer_bytes),
                    "payload_revision": payload_revision, "payload_manifest_sha256": digest(payload_manifest),
                    "registry_revision": source_revision, "registry_manifest_sha256": digest(source_manifest),
                    "registry_source_sha256": digest(registry_content), "registry_policy_sha256": digest(policy_content),
                })
                receipt_sha256 = evidence.pop("receipt_sha256")
                self.assertEqual(receipt_sha256, digest(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()))


if __name__ == "__main__":
    unittest.main()
