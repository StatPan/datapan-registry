import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import audit_provider_result_codes as audit
import check_provider_result_code_guide as guides


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = self.root / "1234"
        self.run.mkdir()
        self.row = {"status": "failed", "http_status": 200, "identity_key": "data_go_kr:1:2",
                    "operation": "test", "provider_status": {"code": "000", "ok": False, "source": "resultCode/resultMsg"}}

    def write(self, *, receipt_id="1234", duplicate=False, inner_digest=None, identity_digest=None, status_mismatch=False):
        counts = dict.fromkeys(("verified", "failed", "skipped", "unknown"), 0)
        counts[self.row["status"]] = 1
        raw = json.dumps({"results": [self.row], "summary": {"total": 1, **counts}}).encode()
        if status_mismatch:
            counts["failed"] = 0
        exact = {"count": 1, "sha256": identity_digest or audit.digest([self.row["identity_key"]])}
        receipt = {"schema_version": "datapan.runtime-freshness-run-receipt.v1", "run_id": receipt_id,
                   "combined_verification": {"path": "consolidated/verification.json", "bytes": len(raw),
                                             "sha256": inner_digest or audit.sha(raw)},
                   "identity_equality": {"equal": True, "planned": exact, "reported": exact,
                                         "identity_algorithm": "data_go_kr.batch-plan-identity-key.v1",
                                         "result_identity_field": "identity_key", "result_mapping_fields": ["dataset_id", "operation"],
                                         "digest_algorithm": "sha256-canonical-json-array.v1"},
                   "generated_at": "2026-12-13T00:00:00Z",
                   "summary": {"expected_shards": 1, "shards": 1, "planned_operations": 1, "reported_results": 1, **counts},
                   "redaction": dict.fromkeys(("secret_values_present", "secret_hashes_present", "request_urls_present", "response_bodies_present"), False),
                   "shards": [{"shard_index": 0, "operation_count": 1, "exit_code": 0,
                               "batch_plan": {"path": "plan.json", "bytes": 1, "sha256": "a" * 64},
                               "verification": {"path": "verification.json", "bytes": 1, "sha256": "b" * 64}}]}
        zip_path = self.run / "receipt.zip"
        with ZipFile(zip_path, "w") as z:
            z.writestr("run-receipt.json", json.dumps(receipt))
            z.writestr("verification.json", raw)
            if duplicate:
                with self.assertWarns(UserWarning):
                    z.writestr("verification.json", raw)
        (self.run / "meta").write_text(f"5678\tsha256:{audit.sha(zip_path.read_bytes())}\n")

    def test_verified_zip_and_strict_filter(self):
        self.write()
        receipts, selected, verified = audit.observations(self.root)
        self.assertEqual(receipts[0]["run_id"], "1234")
        self.assertEqual(selected[self.row["identity_key"], "test"], [("1234", "000", None, True, False)])
        self.assertFalse(verified)
        for field, bad_value in [("http_status", "200"), ("status", "verified"), ("provider_status", {"code": 0})]:
            with self.subTest(field=field), patch.dict(self.row, {field: bad_value}):
                self.write()
                self.assertFalse(audit.observations(self.root)[1])

    def test_tamper_boundaries(self):
        for kwargs, message in [({"receipt_id": "1235"}, "run ID"), ({"duplicate": True}, "duplicate"),
                                ({"inner_digest": "0" * 64}, "verification binding"),
                                ({"identity_digest": "0" * 64}, "identity set"), ({"status_mismatch": True}, "status counts")]:
            with self.subTest(kwargs=kwargs):
                self.write(**kwargs)
                with self.assertRaisesRegex(ValueError, message):
                    audit.read_run(self.run)
        self.write()
        with (self.run / "receipt.zip").open("ab") as f:
            f.write(b"x")
        with self.assertRaisesRegex(ValueError, "ZIP digest"):
            audit.read_run(self.run)

    def test_duplicate_json_is_not_last_wins(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            audit.strict_json(b'{"code":"000","code":"200"}')


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.evidence = audit.Evidence(ROOT)
        self.ref = {"path": "reports/exact.json", "sha256": "a" * 64}
        self.path = {"kind": "json_pointer", "value": "#/header/resultCode"}
        locator = [{"locator": {"source_id": "capture"}}]
        self.fact = {"path": self.path, "value_type": "string", "status": "documented",
                     "evidence_strength": "explicit_documentation", "source_refs": locator,
                     "success_values": {"status": "documented", "values": ["000", "OK"], "source_refs": locator},
                     "error_values": {"status": "documented", "values": ["1"], "source_refs": locator}}
        self.branch = {"http_status_code": 200, "payload": {"kind": "json", "status": "documented"},
                       "documented_fields": [{"path": self.path, "value_type": "string", "status": "documented"}],
                       "provider_result_codes": self.fact}
        self.document = {"parse_status": "parsed_complete", "source_bindings": [{"source_id": "capture"}],
                         "response_contract": {"success_branches": [self.branch], "documented_http_error_branches": []}}

    def test_extract_preserving_typed_source_and_error_sets(self):
        positives, errors, conflict = audit.facts(self.evidence, self.document, self.ref, {"000"})
        self.assertFalse(conflict)
        self.assertEqual(positives[0]["matching_literals"], ["000"])
        pred = positives[0]["provider_result_codes"]
        self.assertEqual(pred["path"], self.path)
        self.assertEqual(pred["success_values"], ["000", "OK"])
        self.assertNotIn("error_values", pred)
        self.assertEqual(pred["source_refs"][0]["json_pointer"], "#/response_contract/success_branches/0/provider_result_codes")
        self.assertEqual(pred["source_refs"][0]["sha256"], self.ref["sha256"])
        self.assertEqual(errors[0]["provider_result_codes"]["error_values"], ["1"])
        self.assertEqual(errors[0]["matching_literals"], [])

    def test_example_has_positive_only_and_never_coerces_leading_zeros(self):
        self.fact.update(status="example_only", evidence_strength="official_success_example", value_type="integer")
        self.fact["success_values"].update(status="example_only", values=[1])
        self.fact["error_values"]["values"] = []
        self.branch["documented_fields"][0]["value_type"] = "integer"
        positives, _, _ = audit.facts(self.evidence, self.document, self.ref, {"1"})
        self.assertEqual(positives[0]["provider_result_codes"]["success_values"], [1])
        self.assertFalse(audit.facts(self.evidence, self.document, self.ref, {"000"})[0])
        self.fact["error_values"]["values"] = [0]
        with self.assertRaisesRegex(ValueError, "cannot provide errors"):
            audit.facts(self.evidence, self.document, self.ref, {"1"})

    def test_unbound_locator_and_conflicting_format(self):
        damaged = copy.deepcopy(self.document)
        damaged["source_bindings"][0]["source_id"] = "another-capture"
        with self.assertRaisesRegex(ValueError, "unbound provider code locator"):
            audit.facts(self.evidence, damaged, self.ref, {"000"})
        self.branch["payload"]["status"] = "conflict"
        self.assertEqual(audit.facts(self.evidence, self.document, self.ref, {"000"}), ([], [], True))

    def test_classification_does_not_mint_review_or_treat_known_error_as_success(self):
        key, operation = "data_go_kr:1:2", "test"
        contract = dict.fromkeys(audit.FIELDS, "bound") | {"operation": operation, "contract_complete": True}
        binding = contract | {"source_id": "data_go_kr", "dataset_id": "1", "operation_key": "2"}
        registrations = {key: [({"operation_id": "registered"}, contract, None)]}
        with patch.object(self.evidence, "document", return_value=(self.document, self.ref)), \
                patch.object(self.evidence, "reviewed", return_value=None):
            positive = audit.classify(self.evidence, key, operation, [("1234", "000", binding, True, False)], registrations)
            self.assertEqual(positive["disposition"], "unknown")
            self.assertEqual(positive["blocking_reason"], "observed_envelope_exact_path_and_type_unproven")
            self.assertIn("documentary_candidates", positive)
            self.assertEqual(positive["unlisted_plan_failure_rows"], 1)
            alternate = audit.classify(self.evidence, key, operation, [("1234", "000", binding, False, True)], registrations)
            self.assertEqual(alternate["blocking_reason"], "unrecognized_failure_envelope")
            self.assertNotIn("documentary_candidates", alternate)
            self.assertNotIn("existing_review", positive)
            conflict = audit.classify(self.evidence, key, operation, [("1234", "1", binding, True, False)], registrations)
            self.assertEqual(conflict["disposition"], "conflict")
            self.assertNotIn("documentary_candidates", conflict)
            unbound = audit.classify(self.evidence, key, operation, [("1234", "000", None, True, False)], registrations)
            self.assertEqual(unbound["blocking_reason"], "missing_complete_runtime_contract_binding")

    def test_matching_literal_in_a_different_document_field_is_not_a_candidate(self):
        self.path["value"] = "#/other/statusCode"
        key = "data_go_kr:1:2"
        contract = dict.fromkeys(audit.FIELDS, "bound") | {"operation": "test", "contract_complete": True}
        binding = contract | {"source_id": "data_go_kr", "dataset_id": "1", "operation_key": "2"}
        registration = {key: [({"operation_id": "id"}, contract, None)]}
        with patch.object(self.evidence, "document", return_value=(self.document, self.ref)):
            result = audit.classify(self.evidence, key, "test", [("1234", "000", binding, True, True)], registration)
        self.assertEqual(result["blocking_reason"], "no_matching_typed_success_declaration")

    def test_flat_catalogue_label_is_not_a_typed_declaration(self):
        raw = {"data_format": "XML", "response_param_nm_en": "resultCode,resultMsg",
               "response_param_nm": '"조회성공 1, 실패 0","메시지"'}
        hint = audit.catalogue_hint({"source": {"raw": raw}}, (1, 2), self.ref)
        self.assertIn("exact_xml_qname_path", hint["missing"])
        self.assertNotIn("provider_result_codes", hint)
        raw["response_param_nm_en"] = "unrelated,resultMsg"
        self.assertIsNone(audit.catalogue_hint({"source": {"raw": raw}}, (1, 2), self.ref))


class GuideTests(unittest.TestCase):
    def test_xml_example_path_preserves_namespace_and_lexical_type(self):
        path, literal = guides.code_path('<r xmlns="urn:provider"><resultCode>000</resultCode></r>')
        self.assertEqual(path, [{"namespace": "urn:provider", "local_name": "r"},
                                {"namespace": "urn:provider", "local_name": "resultCode"}])
        self.assertEqual(literal, "000")

    def test_missing_duplicate_and_entities_are_rejected(self):
        cases = ["<r/>", "<r><resultCode>1</resultCode><resultCode>1</resultCode></r>",
                 '<!DOCTYPE r [<!ENTITY a "1">]><r><resultCode>&a;</resultCode></r>']
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                guides.code_path(value)

    def test_provenance_carries_no_runtime_review(self):
        data = audit.strict_json(guides.PROVENANCE.read_bytes())
        self.assertEqual(data["review_status"], "not_reviewed_for_runtime")
        self.assertEqual(len({row["operation_id"] for row in data["operations"]}), 4)


if __name__ == "__main__":
    unittest.main()
