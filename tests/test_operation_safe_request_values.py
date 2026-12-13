from __future__ import annotations

import copy
import json
import sys
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import operation_safe_request_values as safe


class SafeRequestValuesTest(unittest.TestCase):
    def setUp(self):
        self.endpoint = "https://apis.data.go.kr/example/list"
        self.catalogue = {
            "list_id": "100", "operation_seq": "200", "operation_nm": "Public list",
            "operation_url": self.endpoint, "api_type": "REST", "is_charged": "무료",
            "is_confirmed_for_dev_nm": "자동승인", "is_confirmed_for_prod_nm": "자동승인",
            "is_deleted": "N", "is_list_deleted": "N", "share_scope_nm": "행정/공공/민간",
        }
        self.op = {
            "name": "Public list", "endpoint": self.endpoint,
            "request_params": [{"name": "serviceKey"}, {"name": "pageNo"},
                               {"name": "numOfRows", "label": "한 페이지 결과 수 (기본값: 10, 최대값: 100)"},
                               {"name": "identifier"}],
            "response_params": [], "source": {"system": "data.go.kr", "raw": self.catalogue},
        }
        self.dataset = {"id": "100", "source": {"raw": self.catalogue}}
        self.manifest = {
            "operation_id": "a" * 64, "protocol": "REST",
            "provenance": {"provider": "data.go.kr", "source_system": "data.go.kr", "dataset_id": "100",
                           "operation_name": "Public list", "upstream_operation_key": "200"},
            "transport": {"endpoint": self.endpoint, "method": "GET", "action": None},
            "requirements": {"auth_parameter_names": ["serviceKey"],
                             "all_request_parameters": copy.deepcopy(self.op["request_params"])},
        }
        self.rights = {
            "@type": "Dataset", "@context": "https://schema.org", "identifier": "100", "license": dict(safe.RIGHTS),
            "url": "https://www.data.go.kr/data/100/openapi.do", "isAccessibleForFree": True,
        }
        self.params = [
            {"name": "serviceKey", "in": "query", "required": True, "type": "string", "x-example": "never-store-secret"},
            {"name": "pageNo", "in": "query", "required": True, "type": "integer", "example": 1,
             "description": "페이지 번호", "minimum": 1},
            {"name": "numOfRows", "in": "query", "required": True, "type": "string"},
            {"name": "identifier", "in": "query", "required": True, "type": "string", "example": "never-store-id"},
        ]
        self.declaration = {"summary": "Public list", "operationId": "list", "description": "List public facts",
                            "responses": {"200": {"description": "OK"}}}
        self.item = {"parameters": self.params, "get": self.declaration}
        self.document = {"swagger": "2.0", "info": {"title": "Public list", "version": "1"},
                         "host": "apis.data.go.kr", "basePath": "/example", "schemes": ["https"],
                         "paths": {"/list": self.item}}
        self.review = {"identity_key": "data_go_kr:100:200", "operation_id": "a" * 64, "endpoint": self.endpoint,
                       "official_operation_id": "list", "effect": "reviewed_read_only_retrieval",
                       "retrieved_at": "2026-12-13T00:00:00Z"}

    def derive(self, *, bind=True):
        raw = ('<input type="hidden" id="publicDataPk" value="100">'
               f'<script type="application/ld+json">{json.dumps(self.rights)}</script>'
               f'<script>const swaggerJson = `{json.dumps(self.document, ensure_ascii=False)}`;</script>').encode()
        if bind:
            self.review["sha256"] = safe.sha256(raw)
        return safe.derive(self.dataset, self.op, 0, self.manifest, raw, self.review,
                           registry_sha="b" * 64, manifest_sha="c" * 64, registry_pointer="#/0/operations/0")

    def test_only_bounded_required_controls_with_exact_selectors(self):
        evidence = self.derive()
        self.assertEqual(evidence, self.derive())
        self.assertEqual(evidence["status"], "partial")
        self.assertFalse(evidence["runtime_executable"])
        self.assertEqual(evidence["unresolved_official_required_params"], ["identifier"])
        self.assertEqual(evidence["safe_required_values"], {
            "numOfRows": {"value": "10", "declaration_pointer": "#/paths/~1list/parameters/2",
                          "source_selector": {"kind": "catalogue", "json_pointer": "#/0/operations/0/request_params/2/label"}},
            "pageNo": {"value": "1", "declaration_pointer": "#/paths/~1list/parameters/1",
                       "source_selector": {"kind": "inline_swagger", "json_pointer": "#/paths/~1list/parameters/1/example"}},
        })
        self.assertNotIn("never-store", json.dumps(evidence))

    def test_bounded_values_reject_conflicts_unknown_and_unproven_limits(self):
        for extra in ({"maximum": 0}, {"enum": [True]}, {"default": 2}, {"minimum": 1, "exclusiveMinimum": True},
                      {"example": "https://external.example/"}, {"example": 2}, {"example": True},
                      {"example": None}, {"pattern": "^1$"}, {"example": "1"}):
            with self.subTest(extra=extra):
                self.assertIsNone(safe.published_value({**self.params[1], **extra}, None, page=True))
        self.assertIsNone(safe.published_value(self.params[2], "한 페이지 결과 수 (기본값: 11, 최대값: 100)", page=False))
        self.assertIsNone(safe.published_value(self.params[2], "한 페이지 결과 수 (기본값: 10, 최대값: 5)", page=False))
        self.assertIsNone(safe.published_value({**self.params[1], "description": "계정 ID"}, None, page=True))

    def test_source_digest_and_exact_operation_id(self):
        self.derive()
        self.declaration["operationId"] = "different"
        with self.assertRaisesRegex(safe.Rejected, "source_digest_mismatch"):
            self.derive(bind=False)
        with self.assertRaisesRegex(safe.Rejected, "effect_not_admitted"):
            self.derive()

    def test_rights_unknown_or_registry_restricted(self):
        self.rights["license"]["name"] = "unknown"
        with self.assertRaisesRegex(safe.Rejected, "rights_not_admitted"):
            self.derive()
        self.rights["license"] = safe.RIGHTS
        self.dataset["third_party_rights"] = True
        with self.assertRaisesRegex(safe.Rejected, "catalogue_access_not_admitted"):
            self.derive()

    def test_mixed_verb_and_catalogue_mismatch_are_rejected(self):
        self.item["post"] = {**self.declaration, "summary": "Mutation"}
        with self.assertRaisesRegex(safe.Rejected, "operation_method_ambiguous"):
            self.derive()
        del self.item["post"]
        self.params[2]["name"] = "otherParam"
        with self.assertRaisesRegex(safe.Rejected, "parameter_contract_conflict"):
            self.derive()

    def test_operation_level_optional_override_and_duplicate_rejected(self):
        override = {**self.params[1], "required": False}
        self.declaration["parameters"] = [override]
        self.assertNotIn("pageNo", self.derive()["safe_required_values"])
        self.declaration["parameters"].append(override)
        with self.assertRaisesRegex(safe.Rejected, "parameter_ambiguous"):
            self.derive()

    def test_historical_replay_reads_only_pinned_git_data_and_checks_digest(self):
        raw = b'{"pinned":true}'
        process = mock.Mock(returncode=0, stdout=raw)
        with mock.patch.object(safe.subprocess, "run", return_value=process) as git:
            self.assertEqual(safe.read_historical_json("reports/input.json", safe.sha256(raw))[0], {"pinned": True})
            self.assertEqual(git.call_args.args[0], ["git", "show", f"{safe.HISTORICAL_REVISION}:reports/input.json"])
            with self.assertRaisesRegex(safe.Rejected, "historical_input_digest_mismatch"):
                safe.read_historical_json("reports/input.json", "a" * 64)
            process.stdout = (b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 10\n")
            with self.assertRaisesRegex(safe.Rejected, "historical_lfs_pointer_mismatch"):
                safe.read_historical_json("data/input.json", "b" * 64)

    def test_historical_receipt_counts_and_supplement_remain_distinct(self):
        contract = ROOT / "contracts/operation-safe-request-values"
        recorded = json.loads((contract / f"assessment-{safe.RUN}.json").read_text())
        historical, sha = safe.read_historical_json(f"reports/runtime-freshness-imports/{safe.RUN}.json",
                                                   recorded["historical_import_sha256"])
        replay = safe.historical_assessment(historical, list(reversed(recorded["operations"])))
        self.assertEqual({k: recorded[k] for k in replay}, replay)
        self.assertEqual(recorded["historical_import_sha256"], sha)
        self.assertEqual((replay["historical_missing_required_ops"], replay["historical_missing_required_dataset_ids"]),
                         (553, 258))
        self.assertEqual(replay["confirmed_skip_transitions"], 0)
        self.assertEqual(replay["supplemental_v3_missing_params"], "not_supplied_not_inferred")
        with self.assertRaisesRegex(safe.Rejected, "historical_identity_mismatch"):
            safe.historical_assessment(historical, [{**recorded["operations"][0], "dataset_id": "different"}])


if __name__ == "__main__":
    unittest.main()
