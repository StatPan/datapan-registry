from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import tempfile
import unittest


SCRIPT = pathlib.Path(__file__).parents[1] / "scripts" / "project-runtime-freshness-recovery.py"
SPEC = importlib.util.spec_from_file_location("project_runtime_freshness_recovery", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ProjectRuntimeFreshnessRecoveryTest(unittest.TestCase):
    def write(self, path: pathlib.Path, value: object) -> None:
        path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")

    def run_fixture(self, root: pathlib.Path, result: dict[str, object], observations: dict[str, object], run_id: str):
        report, run_receipt = root / f"{run_id}-report.json", root / f"{run_id}-run-receipt.json"
        catalog, observation_path = root / "catalog.json", root / f"{run_id}-observations.json"
        output = root / f"{run_id}-import-receipt.json"
        identity = f"data_go_kr:{result['dataset_id']}:{result['operation']}"
        bound_result = {**result, "identity_key": identity}
        self.write(report, {"results": [bound_result]})
        data = report.read_bytes()
        statuses = {"verified": 0, "failed": 0, "skipped": 0, "unknown": 0}
        status = str(result.get("status", "unknown"))
        statuses[status if status in statuses else "unknown"] += 1
        identity_digest = hashlib.sha256(
            json.dumps([identity], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        identity_set = {"count": 1, "sha256": identity_digest}
        binding = result.get("contract_binding")
        self.write(run_receipt, {
            "schema_version": "datapan.runtime-freshness-run-receipt.v1",
            "generated_at": "2026-07-11T12:00:00Z",
            "run_id": run_id,
            "summary": {"expected_shards": 1, "shards": 1, "planned_operations": 1, "reported_results": 1, **statuses},
            "identity_equality": {
                "identity_algorithm": "data_go_kr.batch-plan-identity-key.v1",
                "result_identity_field": "identity_key",
                "result_mapping_fields": ["dataset_id", "operation"],
                "digest_algorithm": "sha256-canonical-json-array.v1",
                "planned": identity_set,
                "reported": identity_set,
                "equal": True,
            },
            "combined_verification": {"path": report.name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()},
            "shards": [{
                "shard_index": 0, "operation_count": 1, "exit_code": 0,
                "batch_plan": {"path": "batch-plan.json", "bytes": 1024, "sha256": binding["plan_sha256"] if isinstance(binding, dict) else "a" * 64},
                "verification": {"path": "verification.json", "bytes": 1024, "sha256": "b" * 64},
            }],
            "redaction": {"secret_values_present": False, "secret_hashes_present": False, "request_urls_present": False, "response_bodies_present": False},
        })
        self.write(catalog, {
            "source_id": "data_go_kr",
            "rules": [{"rule_id": "missing-params", "status": "verified", "match": {"kind": "field_equals", "field": "reason", "value": "missing_required_params", "case_sensitive": False}, "classification": "bad_request"}],
        })
        self.write(observation_path, observations)
        return MODULE.build(report, run_receipt, catalog, observation_path, output)

    def test_classified_failure_then_healthy_result_emits_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            empty = {"schema_version": "datapan.failure-observations.v1", "generated_at": "2026-07-11T10:00:00Z", "observations": []}
            failed = {"dataset_id": "d", "operation": "o", "dependency_class": "data_go_kr_gateway", "status": "skipped", "reason": "missing_required_params", "verified_at": "2026-07-11T11:00:00Z"}
            receipt, observations = self.run_fixture(root, failed, empty, "failed")
            self.assertEqual(receipt["summary"]["classified_failures"], 1)
            self.assertEqual(observations["observations"][0]["failure_class"], "parameter")
            healthy = {"dataset_id": "d", "operation": "o", "dependency_class": "data_go_kr_gateway", "status": "verified", "reason": "ok", "verified_at": "2026-07-11T12:00:00Z"}
            recovered, updated = self.run_fixture(root, healthy, observations, "healthy")
            self.assertEqual(recovered["summary"]["healthy_recoveries"], 1)
            self.assertTrue(updated["observations"][-1]["healthy"])
            self.assertEqual(updated["observations"][-1]["subject_id"], observations["observations"][0]["subject_id"])

    def test_unmatched_failure_is_explicit_and_not_observed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            empty = {"schema_version": "datapan.failure-observations.v1", "generated_at": "2026-07-11T10:00:00Z", "observations": []}
            failed = {"dataset_id": "d", "operation": "o", "status": "failed", "reason": "HTTP 403", "verified_at": "2026-07-11T11:00:00Z"}
            receipt, observations = self.run_fixture(root, failed, empty, "unclassified")
            self.assertEqual(receipt["summary"]["unclassified_failures"], 1)
            self.assertEqual(receipt["results"][0]["disposition"], "unclassified_failure")
            self.assertEqual(observations["observations"], [])

    def test_import_receipt_hashes_the_exact_sanitized_result_and_binding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            observations = {"schema_version": "datapan.failure-observations.v1", "generated_at": "2026-07-11T10:00:00Z", "observations": []}
            binding = {
                "schema_version": "datapan.runtime-evidence-contract-binding.v1", "identity_key": "data_go_kr:d:o",
                "source_id": "data_go_kr", "dataset_id": "d", "upstream_api_id": "api-d", "operation_key": "o", "run_id": "bound",
                **{key: "a" * 64 for key in (
                    "source_identity_sha256", "method_action_sha256", "parameter_contract_sha256", "contract_sha256",
                    "source_snapshot_sha256", "operation_manifest_sha256", "plan_sha256",
                )},
            }
            result = {"dataset_id": "d", "operation": "o", "dependency_class": "data_go_kr_gateway", "status": "verified", "verified_at": "2026-07-11T12:00:00Z", "checked_at": "2026-07-11T12:00:00Z", "duration_ms": 17, "contract_binding": binding}
            receipt, _ = self.run_fixture(root, result, observations, "bound")
            sanitized_result = json.loads((root / "bound-report.json").read_text(encoding="utf-8"))["results"][0]
            importable_result = MODULE.importer_module().importable_result(sanitized_result)
            expected_result_sha = hashlib.sha256(json.dumps(importable_result, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            raw_result_sha = hashlib.sha256(json.dumps(sanitized_result, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            expected_binding_sha = hashlib.sha256(json.dumps(binding, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

            self.assertEqual(receipt["results"][0]["identity_key"], "data_go_kr:d:o")
            self.assertEqual(receipt["results"][0]["result_sha256"], expected_result_sha)
            self.assertNotEqual(receipt["results"][0]["result_sha256"], raw_result_sha)
            self.assertNotIn("checked_at", importable_result)
            self.assertNotIn("duration_ms", importable_result)
            self.assertEqual(receipt["results"][0]["contract_binding_sha256"], expected_binding_sha)


if __name__ == "__main__":
    unittest.main()
