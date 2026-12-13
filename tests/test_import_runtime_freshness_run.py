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
            "schema_version": "datapan.runtime-freshness-run-receipt.v1",
            "run_id": "run-1",
            "generated_at": "2026-07-11T00:02:00Z",
            "summary": {
                "expected_shards": 1,
                "shards": 1,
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
            "combined_verification": {"path": report.name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()},
            "shards": [{
                "shard_index": 0, "operation_count": 1, "exit_code": 1,
                "batch_plan": {"path": "shard-0/batch-plan.json", "bytes": 1024, "sha256": contract_binding["plan_sha256"]},
                "verification": {"path": "shard-0/verification.json", "bytes": 1024, "sha256": "8" * 64},
            }],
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
            latest["generated_at"] = "2026-07-12T00:00:00+09:00"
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

    def rewrite_report(self, report, receipt, payload):
        self.write_json(report, payload)
        receipt_value = json.loads(receipt.read_bytes())
        data = report.read_bytes()
        receipt_value["combined_verification"].update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        self.write_json(receipt, receipt_value)

    def assert_rejected_unchanged(self, report, receipt, current, summary, reason):
        self.write_json(summary, {"sentinel": True})
        original = current.read_bytes(), summary.read_bytes()
        with mock.patch.object(MODULE, "run") as runner, self.assertRaisesRegex(ValueError, reason):
            MODULE.import_run(report_path=report, receipt_path=receipt, current_path=current,
                              summary_path=summary, datapan_command=["datapan"], apply=True)
        runner.assert_not_called()
        self.assertEqual((current.read_bytes(), summary.read_bytes()), original)

    def test_present_bindings_fail_closed_with_recomputed_outer_digest_and_size(self) -> None:
        cases = {
            "null": (None, "schema"),
            "list": ([], "schema"),
            "bool": (True, "schema"),
            "empty": ({}, "schema"),
            "unknown_key": ({**self.fixture_binding(), "extra": 1}, "schema"),
            "missing_plan": ({k: v for k, v in self.fixture_binding().items() if k != "plan_sha256"}, "schema"),
            "malformed_digest": ({**self.fixture_binding(), "contract_sha256": "A" * 64}, "schema"),
            "digest_trailing_newline": ({**self.fixture_binding(), "source_identity_sha256": "1" * 64 + "\n"}, "exact SHA-256"),
            "unlisted_plan": ({**self.fixture_binding(), "plan_sha256": "9" * 64}, "receipt shard plans"),
            "source_mismatch": ({**self.fixture_binding(), "source_id": "other"}, "identity"),
            "operation_mismatch": ({**self.fixture_binding(), "operation_key": "other"}, "identity"),
            "dataset_mismatch": ({**self.fixture_binding(), "dataset_id": "other"}, "identity"),
            "identity_mismatch": ({**self.fixture_binding(), "identity_key": "data_go_kr:d:other"}, "identity"),
            "run_mismatch": ({**self.fixture_binding(), "run_id": "other"}, "run_id"),
        }
        for case, (binding, reason) in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                report, receipt, current, summary = self.fixture(pathlib.Path(directory))
                payload = json.loads(report.read_bytes())
                payload["results"][0]["contract_binding"] = binding
                self.rewrite_report(report, receipt, payload)
                self.assert_rejected_unchanged(report, receipt, current, summary, reason)

    def test_bound_receipt_requires_valid_distinct_shard_plans_and_real_counts(self) -> None:
        for case, reason in (
            ("missing_shards", "receipt schema"), ("bool_shard_size", "receipt schema"),
            ("bool_count", "receipt result counts"), ("shard_count", "shard counts"),
            ("duplicate_plan", "receipt shard plans"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                report, receipt, current, summary = self.fixture(pathlib.Path(directory))
                value = json.loads(receipt.read_bytes())
                if case == "missing_shards":
                    del value["shards"]
                elif case == "bool_shard_size":
                    value["shards"][0]["batch_plan"]["bytes"] = True
                elif case == "bool_count":
                    value["summary"]["reported_results"] = True
                elif case == "shard_count":
                    value["summary"]["expected_shards"] = 2
                else:
                    payload = json.loads(report.read_bytes())
                    payload["results"].append({"identity_key": "data_go_kr:d:p", "dataset_id": "d", "operation": "p", "status": "failed"})
                    self.rewrite_report(report, receipt, payload)
                    value["combined_verification"] = json.loads(receipt.read_bytes())["combined_verification"]
                    value["summary"].update(expected_shards=2, shards=2, failed=2, planned_operations=2, reported_results=2)
                    identities = {"count": 2, "sha256": MODULE.identity_set_digest({"data_go_kr:d:o", "data_go_kr:d:p"})}
                    value["identity_equality"].update(planned=identities, reported=identities)
                    value["shards"].append({**value["shards"][0], "shard_index": 1})
                self.write_json(receipt, value)
                self.assert_rejected_unchanged(report, receipt, current, summary, reason)

    def test_bound_rows_reconcile_one_source_manifest_pair_and_unique_result_mappings(self) -> None:
        for case, reason in (
            ("source_snapshot_sha256", "source snapshot or operation manifest"),
            ("operation_manifest_sha256", "source snapshot or operation manifest"),
            ("duplicate_operation", "duplicate dataset_id and operation"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                report, receipt, current, summary = self.fixture(pathlib.Path(directory))
                payload = json.loads(report.read_bytes())
                first = payload["results"][0]
                second_binding = {**first["contract_binding"], "identity_key": "data_go_kr:d:p", "operation_key": "p"}
                if case != "duplicate_operation":
                    second_binding[case] = "9" * 64
                    # Vary the plan independently of the source/manifest pair.
                    second_binding["plan_sha256"] = "8" * 64 if case == "operation_manifest_sha256" else "7" * 64
                payload["results"].append({**first, "identity_key": "data_go_kr:d:p",
                                           "operation": "o" if case == "duplicate_operation" else "p",
                                           "contract_binding": second_binding})
                self.rewrite_report(report, receipt, payload)
                value = json.loads(receipt.read_bytes())
                identities = {"count": 2, "sha256": MODULE.identity_set_digest({"data_go_kr:d:o", "data_go_kr:d:p"})}
                value["identity_equality"].update(planned=identities, reported=identities)
                value["summary"].update(planned_operations=2, reported_results=2, failed=2)
                if case == "operation_manifest_sha256":
                    first_shard = value["shards"][0]
                    value["shards"].append({**first_shard, "shard_index": 1, "batch_plan": {
                        **first_shard["batch_plan"], "path": "shard-1/batch-plan.json", "sha256": second_binding["plan_sha256"],
                    }})
                    value["summary"].update(expected_shards=2, shards=2)
                else:
                    value["shards"][0]["operation_count"] = 2
                self.write_json(receipt, value)
                self.assert_rejected_unchanged(report, receipt, current, summary, reason)

    def test_receipt_rejects_malformed_timestamp_even_for_a_noop(self) -> None:
        for value in (
            "invalidZ", "2026-02-30T00:00:00Z", "2026-02-29T00:00:00Z",
            "2026-07-11T24:00:00Z", "2026-07-11T24:00:00.000Z",
            "2026-07-11T23:60:00Z", "2026-07-11T23:59:60Z", "2026-07-11X00:00:00Z",
        ):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                report, receipt, current, summary = self.fixture(pathlib.Path(directory))
                current.write_bytes(report.read_bytes())
                receipt_value = json.loads(receipt.read_bytes())
                receipt_value["generated_at"] = value
                self.write_json(receipt, receipt_value)
                self.assert_rejected_unchanged(report, receipt, current, summary, "generated_at")

    def test_evaluation_time_compares_exact_fraction_across_timezones(self) -> None:
        for latest_fraction, incoming_fraction, keep_latest in (
            ("123456900", "123456100", True),
            ("123456100", "123456900", False),
            ("123456100", "1234561", False),
        ):
            with self.subTest(latest_fraction=latest_fraction, incoming_fraction=incoming_fraction), tempfile.TemporaryDirectory() as directory:
                report, receipt, current, summary = self.fixture(pathlib.Path(directory))
                latest_time = f"2026-07-12T00:00:00.{latest_fraction}+09:00"
                incoming_time = f"2026-07-11T15:00:00.{incoming_fraction}Z"
                latest = json.loads(current.read_bytes())
                latest["generated_at"] = latest_time
                self.write_json(current, latest)
                incoming = json.loads(receipt.read_bytes())
                incoming["generated_at"] = incoming_time
                self.write_json(receipt, incoming)
                with mock.patch.object(MODULE, "run", side_effect=self.fake_datapan):
                    MODULE.import_run(report_path=report, receipt_path=receipt, current_path=current,
                                      summary_path=summary, datapan_command=["datapan"], apply=True)
                self.assertEqual(json.loads(current.read_bytes())["generated_at"],
                                 latest_time if keep_latest else incoming_time)

    def test_current_verification_rejects_hour_and_offset_rollover_before_merge(self) -> None:
        for value in ("2026-07-11T24:00:00Z", "2026-07-11T12:00:00+00:60"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                report, receipt, current, summary = self.fixture(pathlib.Path(directory))
                latest = json.loads(current.read_bytes())
                latest["generated_at"] = value
                self.write_json(current, latest)
                self.assert_rejected_unchanged(report, receipt, current, summary, "current verification generated_at")

    def test_valid_utc_timestamp_keeps_original_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report, receipt, current, summary = self.fixture(pathlib.Path(directory))
            value = "2028-02-29T23:59:59.000000123Z"
            receipt_value = json.loads(receipt.read_bytes())
            receipt_value["generated_at"] = value
            self.write_json(receipt, receipt_value)
            original = receipt.read_bytes()
            with mock.patch.object(MODULE, "run", side_effect=self.fake_datapan):
                proposal = MODULE.import_run(report_path=report, receipt_path=receipt, current_path=current,
                                             summary_path=summary, datapan_command=["datapan"], apply=True)
            self.assertEqual(json.loads(current.read_bytes())["generated_at"], value)
            self.assertEqual(receipt.read_bytes(), original)
            self.assertEqual(proposal["receipt_sha256"], hashlib.sha256(original).hexdigest())

    def test_duration_ms_is_optional_but_malformed_values_are_never_ignored(self) -> None:
        for duration in (None, True, False, -1, 1.0, "17", [], {}):
            with self.subTest(duration=duration), tempfile.TemporaryDirectory() as directory:
                report, receipt, current, summary = self.fixture(pathlib.Path(directory))
                payload = json.loads(report.read_bytes())
                payload["results"][0]["duration_ms"] = duration
                self.rewrite_report(report, receipt, payload)
                self.assert_rejected_unchanged(report, receipt, current, summary, "duration_ms")

    def test_legacy_unbound_without_shard_metadata_still_imports(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report, receipt, current, summary = self.fixture(pathlib.Path(directory))
            payload = json.loads(report.read_bytes())
            del payload["results"][0]["contract_binding"]
            del payload["results"][0]["duration_ms"]
            self.rewrite_report(report, receipt, payload)
            receipt_value = json.loads(receipt.read_bytes())
            del receipt_value["shards"]
            self.write_json(receipt, receipt_value)
            with mock.patch.object(MODULE, "run", side_effect=self.fake_datapan):
                MODULE.import_run(report_path=report, receipt_path=receipt, current_path=current,
                                  summary_path=summary, datapan_command=["datapan"], apply=True)
            self.assertNotIn("contract_binding", json.loads(current.read_bytes())["results"][-1])

    def test_timing_is_not_persisted_even_if_a_future_schema_allows_it(self) -> None:
        payload = {"dataset_id": "d", "duration_ms": 0}
        with mock.patch.object(MODULE, "verification_result_fields", return_value=frozenset(payload)):
            self.assertEqual(MODULE.importable_result(payload), {"dataset_id": "d"})
        self.assertEqual(payload["duration_ms"], 0)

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
