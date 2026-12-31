from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import tempfile
import unittest


ROOT = pathlib.Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "validate-release-report-artifacts.py"
SPEC = importlib.util.spec_from_file_location("validate_release_report_artifacts", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

CATALOG_REFERENCE = "reports/data-go-kr/error-action-catalog.json"
CATALOG_SCHEMA = "https://schemas.datapan.dev/datapan.error-action-catalog.v1.schema.json"


class ValidateReleaseReportArtifactsErrorActionCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.catalog_path = self.root / CATALOG_REFERENCE
        self.catalog_path.parent.mkdir(parents=True)
        self.manifest_path = self.root / "manifest.json"
        self.catalog_bytes = (
            json.dumps(
                {
                    "schema_version": "datapan.error-action-catalog.v1",
                    "generated_at": "2026-12-26T00:00:00Z",
                    "provider": "data.go.kr",
                    "source_id": "data_go_kr",
                    "summary": {
                        "rules": 0,
                        "blocking_rules": 0,
                        "manual_review_rules": 0,
                        "unknown_signature_rules": 0,
                    },
                    "rules": [],
                },
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
        self.catalog_path.write_bytes(self.catalog_bytes)

    def write_manifest(self, artifact: dict[str, object] | None) -> None:
        artifacts = [] if artifact is None else [artifact]
        self.manifest_path.write_text(
            json.dumps(
                {
                    "schema_version": "datapan.release-manifest.v1",
                    "artifact_count": len(artifacts),
                    "artifacts": artifacts,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def valid_artifact(self) -> dict[str, object]:
        return {
            "path": CATALOG_REFERENCE,
            "kind": "error_action_catalog",
            "bytes": len(self.catalog_bytes),
            "sha256": hashlib.sha256(self.catalog_bytes).hexdigest(),
            "schema": CATALOG_SCHEMA,
        }

    def test_manifest_bound_error_action_catalog_passes(self) -> None:
        self.write_manifest(self.valid_artifact())
        MODULE.validate_error_action_catalog_binding(self.manifest_path, self.catalog_path)

    def test_missing_error_action_catalog_binding_fails(self) -> None:
        self.write_manifest(None)
        with self.assertRaisesRegex(ValueError, "not listed"):
            MODULE.validate_error_action_catalog_binding(self.manifest_path, self.catalog_path)

    def test_wrong_error_action_catalog_kind_fails(self) -> None:
        artifact = self.valid_artifact()
        artifact["kind"] = "error_catalog"
        self.write_manifest(artifact)
        with self.assertRaisesRegex(ValueError, "expected error_action_catalog"):
            MODULE.validate_error_action_catalog_binding(self.manifest_path, self.catalog_path)

    def test_wrong_error_action_catalog_schema_fails(self) -> None:
        artifact = self.valid_artifact()
        artifact["schema"] = "https://schemas.datapan.dev/datapan.error-catalog.v1.schema.json"
        self.write_manifest(artifact)
        with self.assertRaisesRegex(ValueError, "manifest schema expected"):
            MODULE.validate_error_action_catalog_binding(self.manifest_path, self.catalog_path)

    def test_stale_error_action_catalog_bytes_fails(self) -> None:
        artifact = self.valid_artifact()
        artifact["bytes"] = int(artifact["bytes"]) + 1
        self.write_manifest(artifact)
        with self.assertRaisesRegex(ValueError, "manifest bytes expected"):
            MODULE.validate_error_action_catalog_binding(self.manifest_path, self.catalog_path)

    def test_stale_error_action_catalog_sha256_fails(self) -> None:
        artifact = self.valid_artifact()
        artifact["sha256"] = "0" * 64
        self.write_manifest(artifact)
        with self.assertRaisesRegex(ValueError, "manifest sha256 expected"):
            MODULE.validate_error_action_catalog_binding(self.manifest_path, self.catalog_path)

    def test_checked_in_manifest_and_distribution_workflow_bind_catalog(self) -> None:
        MODULE.validate_error_action_catalog_binding(
            ROOT / "manifest.json",
            ROOT / CATALOG_REFERENCE,
        )
        manifest_schema = json.loads(
            (ROOT / "schemas/datapan.release-manifest.v1.schema.json").read_text(encoding="utf-8")
        )
        self.assertIn(
            "error_action_catalog",
            manifest_schema["$defs"]["artifact"]["properties"]["kind"]["enum"],
        )
        distribution_workflow = (
            ROOT / ".github/workflows/huggingface-distribution.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("--manifest manifest.json", distribution_workflow)
        self.assertNotIn(
            "--extra reports/data-go-kr/error-action-catalog.json",
            distribution_workflow,
        )


if __name__ == "__main__":
    unittest.main()
