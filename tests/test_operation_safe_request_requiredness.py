from __future__ import annotations

import json
from collections import Counter
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from operation_safe_request_inventory import classify, operation_inventory
from operation_safe_request_requiredness import bucket, flags_for_operation
from operation_safe_request_values import Rejected


class RequirednessTest(unittest.TestCase):
    def test_separate_three_way_buckets_and_unknown(self):
        self.assertEqual(bucket(["x"], {"x": False}), "all_optional")
        self.assertEqual(bucket(["x", "y"], {"x": False, "y": True}), "some_optional")
        self.assertEqual(bucket(["x", "y"], {"x": True, "y": True}), "all_required")
        self.assertEqual(bucket(["x", "y"], {"x": False}), "unknown_requiredness")
        self.assertEqual(bucket(["x"], {"x": 0}), "unknown_requiredness")
        self.assertEqual(bucket([], {}), "unknown_requiredness")

    def test_optional_region_mismatch_and_exact_binding(self):
        endpoint = "https://apis.data.go.kr/demo/list"
        registry = {"endpoint": endpoint, "name": "Example list", "request_params": [{"name": "stdgCd"}]}
        row = {"protocol": "REST", "transport": {"endpoint": endpoint, "method": "GET", "action": None},
               "provenance": {"operation_name": "Example list"}}
        region = {"name": "stdgCd", "required": False, "in": "query"}
        operation = {"summary": "Example list", "operationId": "list"}
        document = {"paths": {"/list": {"get": operation, "parameters": [region]}}}
        official_id, selector, flags = flags_for_operation(document, "https://apis.data.go.kr/demo", row, registry)
        self.assertEqual(official_id, "list")
        self.assertEqual(selector, "#/paths/~1list/get")
        self.assertEqual(flags, {"stdgCd": (False, "#/paths/~1list/parameters/0/required")})
        operation["summary"] = "Other operation"
        with self.assertRaisesRegex(Rejected, "official_operation_identity_mismatch"):
            flags_for_operation(document, "https://apis.data.go.kr/demo", row, registry)
        operation["summary"] = "Example list"
        region.pop("required")
        with self.assertRaisesRegex(Rejected, "parameter_not_explicit_query"):
            flags_for_operation(document, "https://apis.data.go.kr/demo", row, registry)

    def test_committed_audit_partitions_the_historical_cohort(self):
        reports = Path(__file__).resolve().parents[1] / "contracts/operation-safe-request-values"
        summary = json.loads((reports / "requiredness-49090621613.json").read_text())
        rows = [json.loads(line) for line in (reports / "requiredness-operations-49090621613.jsonl").read_text().splitlines()]
        self.assertEqual(len({row["identity_key"] for row in rows}), 553)
        self.assertEqual(len(rows), summary["cohort_operations"])
        self.assertEqual(len(summary["captures"]), summary["cohort_dataset_ids"])
        counts = Counter((row["rights"], row["bucket"]) for row in rows)
        for rights, buckets in summary["rights_by_requiredness"].items():
            self.assertEqual(buckets, {kind: counts[rights, kind] for kind in buckets})
        for row in rows:
            binding = row.get("binding", {})
            if source := binding.get("capture_dataset_id"):
                self.assertEqual(binding["sha256"], summary["captures"][source]["sha256"])
                self.assertEqual(source, row["identity_key"].split(":")[1])
        self.assertEqual(counts["unrestricted_free", "all_optional"], 203)
        self.assertFalse(summary["observed_v3_missing_params"])

    def test_inventory_filters_cli_defaults_not_catalogue_requiredness(self):
        operation = {"request_params": [
            {"name": "serviceKey"}, {"name": "pageNo"}, {"name": "num-of-rows"}, {"name": "year"},
            {"name": "stdgCd", "label": "지자체코드(법정동코드)"},
            {"name": "base_date", "label": "기준일 (YYYYMMDD)"}, {"name": "keyword"},
        ]}
        result = operation_inventory(operation, "#/0/operations/1")
        self.assertEqual([p["class"] for p in result], ["region_admin", "date_period", "free_text_keyword"])
        self.assertEqual(result[1]["date_format_hint"], "YYYYMMDD")
        self.assertEqual(result[1]["catalogue_selector"], "#/0/operations/1/request_params/5")
        self.assertIsNone(result[1]["declared_type"])
        self.assertEqual(classify("brdt", "생년월일 (YYYYMMDD)"), "other")


if __name__ == "__main__":
    unittest.main()
