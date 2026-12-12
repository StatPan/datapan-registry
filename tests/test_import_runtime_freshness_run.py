from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock


SCRIPT = pathlib.Path(__file__).parents[1] / "scripts" / "import-runtime-freshness-run.py"
SPEC = importlib.util.spec_from_file_location("import_runtime_freshness_run", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ImportRuntimeFreshnessRunTest(unittest.TestCase):
    def write_json(self, path: pathlib.Path, value: object) -> None:
        path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")

    @staticmethod
    def fixture_binding() -> dict[str, str]:
        return {
            "schema_version": "datapan.runtime-evidence-contract-binding.v1",
            "identity_key": "data_go_kr:d:o",
            "source_id": "data_go_kr",
            "dataset_id": "d",
            "upstream_api_id": "api-d",
            "operation_key": "o",
            "source_identity_sha256": "1" * 64,
            "method_action_sha256": "2" * 64,
            "parameter_contract_sha256": "3" * 64,
            "contract_sha256": "4" * 64,
            "source_snapshot_sha256": "5" * 64,
            "operation_manifest_sha256": "6" * 64,
            "run_id": "run-1",
            "plan_sha256": "7" * 64,
        }

    def fixture(self, root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path]:
        report = root / "incoming.json"
        receipt = root / "receipt.json"
        current = root / "current.json"
        summary = root / "summary.json"
        identity = "data_go_kr:d:o"
        contract_binding = self.fixture_binding()
        incoming = {
            "generated_at": "2026-07-11T00:01:00Z",
            "results": [{
                "identity_key": identity,
                "contract_binding": contract_binding,
                "dataset_id": "d",
                "operation": "o",
                "status": "failed",
                "checked_at": "2026-07-11T00:00:00Z",
                "duration_ms": 17,
            }],
        }
        self.write_json(report, incoming)
        data = report.read_bytes()
        identity_set = {"count": 1, "sha256": MODULE.identity_set_digest({identity})}
        self.write_json(receipt, {
            "run_id": "run-1",
            "generated_at": "2026-07-11T00:02:00Z",
            "summary": {
                "planned_operations": 1,
                "reported_results": 1,
                "verified": 0,
                "failed": 1,
                "skipped": 0,
                "unknown": 0,
            },
            "identity_equality": {
                "identity_algorithm": MODULE.IDENTITY_ALGORITHM,
                "result_identity_field": "identity_key",
                "result_mapping_fields": ["dataset_id", "operation"],
                "digest_algorithm": MODULE.IDENTITY_DIGEST_ALGORITHM,
                "planned": identity_set,
                "reported": identity_set,
                "equal": True,
            },
            "combined_verification": {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()},
            "redaction": {"secret_values_present": False, "secret_hashes_present": False, "request_urls_present": False, "response_bodies_present": False},
        })
        self.write_json(current, {
            "generated_at": "2026-07-10T00:00:00Z",
            "results": [{"dataset_id": "old", "operation": "o", "status": "verified"}],
        })
        return report, receipt, current, summary

    @staticmethod
    def fake_datapan(command: list[str]) -> None:
        output = pathlib.Path(command[command.index("--output") + 1])
        if "merge" in command:
            inputs = [pathlib.Path(command[index + 1]) for index, value in enumerate(command) if value == "--input"]
            results = []
            for path in inputs:
                results.extend(json.loads(path.read_text(encoding="utf-8"))["results"])
            output.write_text(json.dumps({"results": results}) + "\n", encoding="utf-8")
        else:
            source = pathlib.Path(command[command.index("--input") + 1])
            results = json.loads(source.read_text(encoding="utf-8"))["results"]
            output.write_text(json.dumps({"summary": {"total": len(results)}}) + "\n", encoding="utf-8")

    def test_dry_run_is_non_mutating_and_failure_does_not_raise_verified(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report, receipt, current, summary = self.fixture(pathlib.Path(directory))
            original = current.read_bytes()
            with mock.patch.object(MODULE, "run", side_effect=self.fake_datapan):
                proposal = MODULE.import_run(report_path=report, receipt_path=receipt, current_path=current, summary_path=summary, datapan_command=["datapan"], apply=False)
            self.assertEqual(current.read_bytes(), original)
            self.assertFalse(summary.exists())
            self.assertEqual(proposal["delta"]["verified"], 0)
            self.assertEqual(proposal["delta"]["failed"], 1)

    def test_apply_writes_only_after_validated_merge(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report, receipt, current, summary = self.fixture(pathlib.Path(directory))
            with mock.patch.object(MODULE, "run", side_effect=self.fake_datapan):
                proposal = MODULE.import_run(report_path=report, receipt_path=receipt, current_path=current, summary_path=summary, datapan_command=["datapan"], apply=True)
            self.assertEqual(proposal["status"], "applied")
            self.assertEqual(len(json.loads(current.read_text(encoding="utf-8"))["results"]), 2)
            imported_results = json.loads(current.read_text(encoding="utf-8"))["results"]
            self.assertEqual(imported_results[-1]["identity_key"], "data_go_kr:d:o")
            self.assertEqual(imported_results[-1]["contract_binding"], self.fixture_binding())
            self.assertNotIn("checked_at", imported_results[-1])
            self.assertNotIn("duration_ms", imported_results[-1])
            self.assertTrue(set(imported_results[-1]).issubset(MODULE.verification_result_fields()))
            self.assertEqual(
                json.loads(current.read_text(encoding="utf-8"))["generated_at"],
                "2026-07-11T00:02:00Z",
            )
            self.assertEqual(proposal["selected"], {
                "total": 1,
                "verified": 0,
                "failed": 1,
                "skipped": 0,
                "unknown": 0,
            })
            self.assertEqual(proposal["selected_identity_set"]["count"], 1)
            self.assertTrue(summary.is_file())

    def test_pinned_cli_merge_round_trip_retains_exact_registry_result_rows(self) -> None:
        cli = os.environ.get("DATAPAN_CI_BIN")
        if not cli:
            self.skipTest("set DATAPAN_CI_BIN to the policy-pinned CLI (required in full verify)")
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            report, receipt, current, summary = self.fixture(root)
            baseline = json.loads(current.read_bytes())
            incoming = json.loads(report.read_bytes())["results"]
            raw_merge = root / "cli-merge.json"
            MODULE.run([cli, "catalog", "verify", "merge", "--input", str(current),
                        "--input", str(report), "--output", str(raw_merge), "--json"])
            raw_rows = json.loads(raw_merge.read_bytes())["results"]
            self.assertEqual(len(raw_rows), len(baseline["results"]) + len(incoming))
            self.assertNotIn("identity_key", raw_rows[-1])
            self.assertNotIn("contract_binding", raw_rows[-1])

            proposal = MODULE.import_run(report_path=report, receipt_path=receipt, current_path=current,
                                         summary_path=summary, datapan_command=[cli], apply=True)
            exact_rows = [*baseline["results"], *(MODULE.importable_result(row) for row in incoming)]
            self.assertEqual(json.loads(current.read_bytes())["results"], exact_rows)
            self.assertEqual(proposal["after"], MODULE.counts({"results": raw_rows}))
            self.assertEqual(json.loads(summary.read_bytes())["summary"], proposal["after"])

    def test_replaying_an_older_slice_does_not_rewind_evaluation_time(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report, receipt, current, summary = self.fixture(pathlib.Path(directory))
            latest = json.loads(current.read_bytes())
            latest["generated_at"] = "2026-07-12T00:00:00Z"
            self.write_json(current, latest)
            with mock.patch.object(MODULE, "run", side_effect=self.fake_datapan):
                MODULE.import_run(report_path=report, receipt_path=receipt, current_path=current,
                                  summary_path=summary, datapan_command=["datapan"], apply=True)
            self.assertEqual(json.loads(current.read_bytes())["generated_at"], latest["generated_at"])

    def test_importable_result_drops_fields_outside_verification_schema(self) -> None:
        imported = MODULE.importable_result({
            "dataset_id": "d",
            "title": "t",
            "operation": "o",
            "provider": "p",
            "dependency_class": "data_go_kr_gateway",
            "status": "verified",
            "identity_key": "data_go_kr:d:o",
            "contract_binding": self.fixture_binding(),
            "duration_ms": 17,
        })
        self.assertEqual(
            imported,
            {
                "dataset_id": "d",
                "title": "t",
                "operation": "o",
                "provider": "p",
                "dependency_class": "data_go_kr_gateway",
                "status": "verified",
                "identity_key": "data_go_kr:d:o",
                "contract_binding": self.fixture_binding(),
            },
        )

    def test_reimport_of_exact_results_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report, receipt, current, summary = self.fixture(pathlib.Path(directory))
            current.write_bytes(report.read_bytes())
            self.write_json(summary, {"summary": {"total": 1}})
            with mock.patch.object(MODULE, "run", side_effect=self.fake_datapan) as runner:
                proposal = MODULE.import_run(report_path=report, receipt_path=receipt, current_path=current, summary_path=summary, datapan_command=["datapan"], apply=False)
            self.assertEqual(proposal["selected_new_results"], 0)
            self.assertEqual(proposal["delta"]["total"], 0)
            self.assertEqual(runner.call_count, 0)  # exact replay preserves both checked-in artifacts

    def test_incorrect_merge_arithmetic_fails_before_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report, receipt, current, summary = self.fixture(pathlib.Path(directory))
            original = current.read_bytes()

            def drop_incoming(command: list[str]) -> None:
                output = pathlib.Path(command[command.index("--output") + 1])
                if "merge" in command:
                    output.write_text(current.read_text(encoding="utf-8"), encoding="utf-8")
                else:
                    output.write_text('{"summary":{"total":1}}\n', encoding="utf-8")

            with mock.patch.object(MODULE, "run", side_effect=drop_incoming), self.assertRaisesRegex(
                ValueError, "arithmetic"
            ):
                MODULE.import_run(
                    report_path=report,
                    receipt_path=receipt,
                    current_path=current,
                    summary_path=summary,
                    datapan_command=["datapan"],
                    apply=True,
                )
            self.assertEqual(current.read_bytes(), original)

    def test_digest_mismatch_fails_before_datapan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report, receipt, current, summary = self.fixture(pathlib.Path(directory))
            report.write_text(report.read_text(encoding="utf-8") + " ", encoding="utf-8")
            with mock.patch.object(MODULE, "run") as runner, self.assertRaisesRegex(ValueError, "digest"):
                MODULE.import_run(report_path=report, receipt_path=receipt, current_path=current, summary_path=summary, datapan_command=["datapan"], apply=True)
            runner.assert_not_called()

    def test_reported_identity_digest_mismatch_fails_before_datapan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report, receipt, current, summary = self.fixture(pathlib.Path(directory))
            payload = json.loads(report.read_text(encoding="utf-8"))
            payload["results"][0]["identity_key"] = "data_go_kr:d:different"
            self.write_json(report, payload)
            receipt_value = json.loads(receipt.read_text(encoding="utf-8"))
            data = report.read_bytes()
            receipt_value["combined_verification"] = {
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
            self.write_json(receipt, receipt_value)
            original = current.read_bytes()
            with mock.patch.object(MODULE, "run") as runner, self.assertRaisesRegex(ValueError, "reported identity"):
                MODULE.import_run(
                    report_path=report,
                    receipt_path=receipt,
                    current_path=current,
                    summary_path=summary,
                    datapan_command=["datapan"],
                    apply=True,
                )
            runner.assert_not_called()
            self.assertEqual(current.read_bytes(), original)

    def test_planned_reported_identity_digest_disagreement_fails_before_datapan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report, receipt, current, summary = self.fixture(pathlib.Path(directory))
            receipt_value = json.loads(receipt.read_text(encoding="utf-8"))
            receipt_value["identity_equality"]["planned"]["sha256"] = "0" * 64
            self.write_json(receipt, receipt_value)
            original = current.read_bytes()
            with mock.patch.object(MODULE, "run") as runner, self.assertRaisesRegex(ValueError, "not exactly equal"):
                MODULE.import_run(
                    report_path=report,
                    receipt_path=receipt,
                    current_path=current,
                    summary_path=summary,
                    datapan_command=["datapan"],
                    apply=True,
                )
            runner.assert_not_called()
            self.assertEqual(current.read_bytes(), original)

    def test_unsafe_field_fails_before_datapan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report, receipt, current, summary = self.fixture(pathlib.Path(directory))
            unsafe = {"results": [{"dataset_id": "d", "operation": "o", "status": "failed", "url": "https://example.test"}]}
            self.write_json(report, unsafe)
            data = report.read_bytes()
            receipt_value = json.loads(receipt.read_text(encoding="utf-8"))
            receipt_value["combined_verification"] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            self.write_json(receipt, receipt_value)
            with mock.patch.object(MODULE, "run") as runner, self.assertRaisesRegex(ValueError, "forbidden field"):
                MODULE.import_run(report_path=report, receipt_path=receipt, current_path=current, summary_path=summary, datapan_command=["datapan"], apply=True)
            runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
