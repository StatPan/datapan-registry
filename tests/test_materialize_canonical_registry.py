from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import tempfile
import unittest
from unittest import mock

import jsonschema


SCRIPT = pathlib.Path(__file__).parents[1] / "scripts" / "materialize-canonical-registry.py"
SPEC = importlib.util.spec_from_file_location("materialize_canonical_registry", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class MaterializeCanonicalRegistryTest(unittest.TestCase):
    def canonical_fixture(self, root: pathlib.Path, payload: bytes = b"canonical\n"):
        digest = hashlib.sha256(payload).hexdigest()
        manifest = root / "manifest.json"
        policy = root / "policy.json"
        output = root / "data" / "registry.json"
        manifest.write_text(json.dumps({
            "source_registry": "data/registry.json",
            "artifacts": [{"path": "data/registry.json", "bytes": len(payload), "sha256": digest}],
        }))
        policy.write_text(json.dumps({"canonical_registry": {
            "provider": "huggingface-dataset",
            "repository": "StatPan/datapan-registry",
            "revision": "1" * 40,
            "path": "data/registry.json",
            "manifest_sha256": digest,
        }}))
        return manifest, policy, output, payload, digest

    def preparation_fixture(self, root: pathlib.Path, payload: bytes = b"candidate registry\n"):
        digest = hashlib.sha256(payload).hexdigest()
        manifest = root / "manifest.json"
        policy = root / "policy.json"
        output = root / "data" / "registry.json"
        manifest.write_text(json.dumps({
            "schema_version": "datapan.release-manifest.v1",
            "source_registry": "data/registry.json",
            "artifacts": [{"path": "data/registry.json", "bytes": len(payload), "sha256": digest}],
        }))
        policy.write_text(json.dumps({
            "canonical_registry": {
                "provider": "huggingface-dataset",
                "repository": "StatPan/datapan-registry",
                "revision": "1" * 40,
                "path": "data/registry.json",
                "manifest_sha256": digest,
            },
            "preparation_backend": {
                "provider": "huggingface-dataset",
                "repository": "StatPan/datapan-registry",
                "revision": "2" * 40,
                "path": "data/registry.json",
                "manifest_binding": "release-manifest-sha256",
                "upload": "immutable-hf-commit",
                "readback": "anonymous-hf-resolve-sha256",
            },
        }))
        return manifest, policy, output, payload, digest

    @staticmethod
    def pointer(payload: bytes) -> bytes:
        return (
            "version https://git-lfs.github.com/spec/v1\n"
            f"oid sha256:{hashlib.sha256(payload).hexdigest()}\n"
            f"size {len(payload)}\n"
        ).encode("ascii")

    def test_canonical_hf_download_is_promoted_only_after_manifest_identity_matches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            manifest, policy, output, payload, digest = self.canonical_fixture(root)
            calls = []

            def fake_download(url: str, destination: pathlib.Path) -> None:
                calls.append(url)
                destination.write_bytes(payload)

            with mock.patch.object(MODULE, "download", fake_download):
                result = MODULE.materialize(policy, manifest, output)
                self.assertEqual(result["status"], "materialized")
                self.assertEqual(result["source"], "huggingface")
                self.assertEqual(result["revision"], "1" * 40)
                self.assertEqual(output.read_bytes(), payload)
                self.assertEqual(calls, [
                    "https://huggingface.co/datasets/StatPan/datapan-registry/resolve/" + "1" * 40 + "/data/registry.json?download=true"
                ])
                reused = MODULE.materialize(policy, manifest, output)
                self.assertEqual(reused["status"], "reused")
                self.assertEqual(len(calls), 1)

    def test_preparation_backend_downloads_immutable_hf_revision_and_replaces_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            manifest, policy, output, payload, digest = self.preparation_fixture(root)
            output.parent.mkdir(parents=True)
            output.write_bytes(self.pointer(payload))
            calls = []

            def fake_download(url: str, destination: pathlib.Path) -> None:
                calls.append(url)
                destination.write_bytes(payload)

            with mock.patch.object(MODULE, "download", fake_download):
                result = MODULE.materialize(policy, manifest, output)
            self.assertEqual(result["status"], "materialized")
            self.assertEqual(result["provider"], "huggingface-dataset")
            self.assertEqual(result["revision"], "2" * 40)
            self.assertEqual(result["sha256"], digest)
            self.assertEqual(output.read_bytes(), payload)
            self.assertEqual(calls, [
                "https://huggingface.co/datasets/StatPan/datapan-registry/resolve/" + "2" * 40 + "/data/registry.json?download=true"
            ])

    def test_pointer_must_match_manifest_before_network_access(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            manifest, policy, output, payload, _digest = self.preparation_fixture(root)
            output.parent.mkdir(parents=True)
            bad = self.pointer(payload).replace(
                hashlib.sha256(payload).hexdigest().encode(),
                b"f" * 64,
            )
            output.write_bytes(bad)
            with mock.patch.object(MODULE, "download") as download:
                with self.assertRaisesRegex(MODULE.IntegrityError, "pointer does not match"):
                    MODULE.materialize(policy, manifest, output)
            download.assert_not_called()

    def test_corrupt_download_is_integrity_failure_and_does_not_replace_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            manifest, policy, output, payload, _digest = self.preparation_fixture(root)
            output.parent.mkdir(parents=True)
            pointer = self.pointer(payload)
            output.write_bytes(pointer)

            def fake_download(_url: str, destination: pathlib.Path) -> None:
                destination.write_bytes(b"wrong")

            with mock.patch.object(MODULE, "download", fake_download):
                with self.assertRaises(MODULE.IntegrityError):
                    MODULE.materialize(policy, manifest, output)
            self.assertEqual(output.read_bytes(), pointer)

    def test_stale_canonical_policy_is_rejected_before_network_access(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            manifest, policy, output, _payload, _digest = self.canonical_fixture(root)
            value = json.loads(policy.read_text())
            value["canonical_registry"]["manifest_sha256"] = "0" * 64
            policy.write_text(json.dumps(value))
            with mock.patch.object(MODULE, "download") as download:
                with self.assertRaisesRegex(MODULE.IntegrityError, "stale"):
                    MODULE.materialize(policy, manifest, output)
            download.assert_not_called()

    def test_stale_canonical_policy_is_rejected_even_with_valid_preparation_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            manifest, policy, output, payload, _digest = self.preparation_fixture(root)
            output.parent.mkdir(parents=True)
            output.write_bytes(payload)
            value = json.loads(policy.read_text())
            value["canonical_registry"]["manifest_sha256"] = "0" * 64
            policy.write_text(json.dumps(value))
            with mock.patch.object(MODULE, "download") as download:
                with self.assertRaisesRegex(MODULE.IntegrityError, "stale"):
                    MODULE.materialize(policy, manifest, output)
            download.assert_not_called()

    def test_check_mode_rejects_stale_policy_before_accepting_existing_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            manifest, policy, output, payload, _digest = self.preparation_fixture(root)
            output.parent.mkdir(parents=True)
            output.write_bytes(payload)
            value = json.loads(policy.read_text())
            value["canonical_registry"]["manifest_sha256"] = "0" * 64
            policy.write_text(json.dumps(value))
            with mock.patch.object(MODULE.sys, "argv", [
                "materialize-canonical-registry.py", "--policy", str(policy),
                "--manifest", str(manifest), "--output", str(output), "--check",
            ]), mock.patch.object(MODULE, "download") as download, \
                    mock.patch("sys.stderr"):
                self.assertEqual(MODULE.main(), MODULE.INTEGRITY_EXIT)
            download.assert_not_called()

    def test_invalid_preparation_backend_is_rejected_before_output_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            manifest, policy, output, payload, _digest = self.preparation_fixture(root)
            output.parent.mkdir(parents=True)
            output.write_bytes(payload)
            value = json.loads(policy.read_text())
            value["preparation_backend"]["revision"] = "0" * 40
            policy.write_text(json.dumps(value))
            with mock.patch.object(MODULE, "download") as download:
                with self.assertRaisesRegex(MODULE.IntegrityError, "nonzero"):
                    MODULE.materialize(policy, manifest, output)
            download.assert_not_called()

    def test_git_lfs_preparation_backend_is_rejected_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            manifest, policy, output, _payload, _digest = self.preparation_fixture(root)
            value = json.loads(policy.read_text())
            value["preparation_backend"]["provider"] = "github-git-lfs"
            policy.write_text(json.dumps(value))
            with mock.patch.object(MODULE, "download") as download:
                with self.assertRaisesRegex(MODULE.IntegrityError, "huggingface-dataset"):
                    MODULE.materialize(policy, manifest, output)
            download.assert_not_called()

    def test_valid_materialized_payload_is_reused_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            manifest, policy, output, payload, digest = self.preparation_fixture(root)
            output.parent.mkdir(parents=True)
            output.write_bytes(payload)
            with mock.patch.object(MODULE, "download") as download:
                result = MODULE.materialize(policy, manifest, output)
            self.assertEqual(result, {"status": "reused", "source": "working_tree", "path": str(output), "sha256": digest})
            download.assert_not_called()

    def test_pointer_parser_remains_compatible_with_health_and_manifest_readers(self) -> None:
        payload = b"candidate registry\n"
        pointer = self.pointer(payload)
        self.assertEqual(MODULE.parse_lfs_pointer(pointer), (hashlib.sha256(payload).hexdigest(), len(payload)))
        huggingface_pointer = pointer.replace(
            b"https://git-lfs.github.com/spec/v1",
            b"https://huggingface.co/datasets/StatPan/datapan-registry/spec/v1",
        )
        self.assertEqual(MODULE.parse_lfs_pointer(huggingface_pointer), (hashlib.sha256(payload).hexdigest(), len(payload)))
        for malformed in (
            pointer.replace(b"spec/v1", b"spec/v2"),
            pointer + b"extra field\n",
            pointer.replace(b"sha256:", b"sha512:"),
            pointer.replace(b"size 19", b"size 0"),
        ):
            with self.subTest(malformed=malformed[:80]):
                with self.assertRaises(MODULE.IntegrityError):
                    MODULE.parse_lfs_pointer(malformed)

    def test_policy_schema_models_hf_preparation_backend_separately_from_published_pin(self) -> None:
        root = pathlib.Path(__file__).parents[1]
        policy = json.loads((root / "policy/registry-distribution.json").read_text(encoding="utf-8"))
        schema = json.loads((root / "schemas/datapan.registry-distribution.v1.schema.json").read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(schema).validate(policy)
        self.assertEqual(policy["canonical_registry"]["provider"], "huggingface-dataset")
        self.assertEqual(policy["preparation_backend"]["provider"], "huggingface-dataset")
        self.assertRegex(policy["preparation_backend"]["revision"], r"^[a-f0-9]{40}$")
        self.assertEqual(policy["preparation_backend"]["manifest_binding"], "release-manifest-sha256")
        self.assertEqual(policy["preparation_backend"]["upload"], "immutable-hf-commit")
        self.assertEqual(policy["preparation_backend"]["readback"], "anonymous-hf-resolve-sha256")
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        registry_artifact = next(
            item for item in manifest["artifacts"] if item["path"] == "data/data-go-kr.registry.json"
        )
        self.assertEqual(policy["canonical_registry"]["manifest_sha256"], registry_artifact["sha256"])
        self.assertEqual(policy["canonical_registry"]["revision"], policy["preparation_backend"]["revision"])
        self.assertNotIn("policy/registry-distribution.json", {item["path"] for item in manifest["artifacts"]})


if __name__ == "__main__":
    unittest.main()
