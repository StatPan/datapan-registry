#!/usr/bin/env python3
"""Unit tests for machine-readable health coverage inventory generation."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts/generate-health-coverage-inventory.py"
SPEC = importlib.util.spec_from_file_location("generate_health_coverage_inventory", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class HealthCoverageInventoryTests(unittest.TestCase):
    def test_build_inventory_exposes_coverage_gap_dual_dates_and_fill_rates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sources_dir = root / "sources"
            sources_dir.mkdir()
            (sources_dir / "data_go_kr.json").write_text(
                json.dumps({"source_id": "data_go_kr", "provider": "data.go.kr", "status": "active"}),
                encoding="utf-8",
            )
            (sources_dir / "kosis.json").write_text(
                json.dumps({"source_id": "kosis", "provider": "KOSIS", "status": "candidate"}),
                encoding="utf-8",
            )
            reg_path = root / "registry.json"
            reg_path.write_text(
                json.dumps(
                    [
                        {
                            "id": "15000001",
                            "title": "테스트 API 1",
                            "organization": "기관A",
                            "operations": [
                                {"name": "op1", "endpoint": "https://api.example.com/v1/op1"},
                                {"name": "op2"},
                            ],
                            "source": {
                                "raw": {
                                    "api_type": "REST",
                                    "update_cycle": "월간",
                                    "updated_at": "2026-12-01",
                                    "is_list_deleted": "N",
                                }
                            },
                        },
                        {
                            "id": "15000002",
                            "title": "테스트 API 2",
                            "organization": "기관B",
                            "operations": [],
                            "source": {
                                "raw": {
                                    "api_type": "LINK",
                                    "updated_at": "2026-11-01",
                                    "is_list_deleted": "Y",
                                }
                            },
                        },
                        {
                            "id": "15000003",
                            "title": "테스트 API 3",
                            "organization": "기관C",
                            "operations": [{"name": "op_no_url"}],
                            "source": {
                                "raw": {
                                    "api_type": "REST",
                                    "updated_at": "2026-10-01",
                                    "is_list_deleted": "N",
                                }
                            },
                        },
                    ]
                ),
                encoding="utf-8",
            )
            clearance_path = root / "clearance.json"
            clearance_path.write_text(
                json.dumps(
                    {
                        "updated_at": "2026-12-23T02:20:00Z",
                        "sources": [
                            {
                                "source_id": "data_go_kr",
                                "clearance_status": "cleared",
                                "allowed_delivery_modes": ["byo_local", "hosted_derived_layer"],
                                "allowed_rights_scope": {"allowed_licenses": ["unrestricted", "kogl_1"]},
                            },
                            {
                                "source_id": "kosis",
                                "clearance_status": "unreviewed",
                                "allowed_delivery_modes": ["byo_local"],
                                "allowed_rights_scope": {"allowed_licenses": []},
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            probe_path = root / "probes.json"
            probe_path.write_text(
                json.dumps({"entries": [{"aliases": {"dataset_id": "15000001"}}]}),
                encoding="utf-8",
            )
            rights_path = root / "source-rights.json"
            rights_path.write_text(
                json.dumps(
                    {
                        "entries": [
                            {
                                "spec_id": "15000002",
                                "update_cycle": "분기",
                                "modified_at": "2026-12-15",
                                "observed_at": "2026-12-23T05:00:00Z",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            inv1 = MOD.build_inventory(
                sources_dir=sources_dir,
                registry_path=reg_path,
                clearance_path=clearance_path,
                probe_catalog_path=probe_path,
                source_rights_path=rights_path,
                registry_recorded_at="2026-12-21T01:54:52+09:00",
            )
            inv2 = MOD.build_inventory(
                sources_dir=sources_dir,
                registry_path=reg_path,
                clearance_path=clearance_path,
                probe_catalog_path=probe_path,
                source_rights_path=rights_path,
                registry_recorded_at="2026-12-21T01:54:52+09:00",
            )
            self.assertEqual(inv1, inv2)
            self.assertEqual(inv1["registry_recorded_at"], "2026-12-20T16:54:52Z")
            self.assertEqual(inv1["summary"]["total_registered_entries"], 4)
            self.assertEqual(inv1["summary"]["health_probed_entries"], 1)
            self.assertEqual(inv1["summary"]["unprobed_entries"], 3)
            self.assertAlmostEqual(inv1["summary"]["health_coverage_percent"], 25.0)
            self.assertEqual(
                inv1["summary"]["by_api_type"],
                {"LINK": 1, "REST": 2, "candidate": 1},
            )

            fill = inv1["summary"]["field_fill_rates"]
            self.assertEqual(fill["id"]["filled"], 4)
            self.assertEqual(fill["update_cadence"]["filled"], 2)
            self.assertEqual(fill["update_cadence"]["empty"], 2)
            self.assertEqual(fill["source_declared_updated_at"]["filled"], 3)
            self.assertEqual(fill["source_declared_updated_at"]["empty"], 1)
            self.assertEqual(fill["operations_count"]["filled"], 2)
            self.assertEqual(fill["operations_count"]["empty"], 2)
            self.assertEqual(fill["callable_operations_count"]["filled"], 1)
            self.assertEqual(fill["callable_operations_count"]["empty"], 3)

            by_id = {e["id"]: e for e in inv1["entries"]}
            self.assertEqual(by_id["data_go_kr:15000001"]["public_scope"], "cleared_whitelist:unrestricted,kogl_1")
            self.assertEqual(by_id["data_go_kr:15000001"]["api_type"], "REST")
            self.assertEqual(by_id["data_go_kr:15000001"]["callable_operations_count"], 1)
            self.assertEqual(by_id["data_go_kr:15000001"]["source_declared_updated_at"], "2026-12-01")
            self.assertEqual(by_id["data_go_kr:15000001"]["registry_recorded_at"], "2026-12-20T16:54:52Z")
            self.assertEqual(by_id["data_go_kr:15000001"]["last_updated_at"], "2026-12-01")
            self.assertEqual(by_id["data_go_kr:15000001"]["spec_defects"], [])
            self.assertTrue(by_id["data_go_kr:15000001"]["spec_ready"])
            self.assertTrue(by_id["data_go_kr:15000001"]["probe_spec_ready"])
            self.assertTrue(by_id["data_go_kr:15000001"]["health_probed"])

            # Optional source-rights enrichment populates update_cadence and newer modified_at.
            self.assertEqual(by_id["data_go_kr:15000002"]["api_type"], "LINK")
            self.assertEqual(by_id["data_go_kr:15000002"]["status"], "deleted")
            self.assertEqual(by_id["data_go_kr:15000002"]["update_cadence"], "분기")
            self.assertEqual(by_id["data_go_kr:15000002"]["source_declared_updated_at"], "2026-12-15")
            self.assertEqual(by_id["data_go_kr:15000002"]["source_rights_observed_at"], "2026-12-23T05:00:00Z")
            self.assertEqual(
                by_id["data_go_kr:15000002"]["spec_defects"],
                ["deleted_status", "zero_operations"],
            )
            self.assertFalse(by_id["data_go_kr:15000002"]["spec_ready"])
            self.assertFalse(by_id["data_go_kr:15000002"]["probe_spec_ready"])
            self.assertFalse(by_id["data_go_kr:15000002"]["health_probed"])

            # REST entry with operations but no endpoint URL is flagged.
            self.assertEqual(by_id["data_go_kr:15000003"]["api_type"], "REST")
            self.assertEqual(by_id["data_go_kr:15000003"]["callable_operations_count"], 0)
            self.assertEqual(
                by_id["data_go_kr:15000003"]["spec_defects"],
                ["missing_callable_endpoint", "missing_update_cadence"],
            )
            self.assertFalse(by_id["data_go_kr:15000003"]["spec_ready"])
            self.assertFalse(by_id["data_go_kr:15000003"]["probe_spec_ready"])

            self.assertEqual(by_id["kosis"]["api_type"], "candidate")
            self.assertEqual(by_id["kosis"]["public_scope"], "unreviewed_byo_local")
            self.assertEqual(by_id["kosis"]["status"], "candidate")
            self.assertEqual(by_id["kosis"]["registry_recorded_at"], "2026-12-20T16:54:52Z")
            self.assertEqual(
                by_id["kosis"]["spec_defects"],
                [
                    "candidate_unregistered_spec",
                    "missing_source_declared_updated_at",
                    "missing_update_cadence",
                    "zero_operations",
                ],
            )
            self.assertFalse(by_id["kosis"]["spec_ready"])
            self.assertFalse(by_id["kosis"]["probe_spec_ready"])

            spec = inv1["summary"]["spec_completeness"]
            self.assertEqual(spec["spec_ready_entries"], 1)
            self.assertAlmostEqual(spec["spec_ready_percent"], 25.0)
            self.assertEqual(spec["probe_spec_ready_entries"], 1)
            self.assertEqual(spec["entries_with_any_defect"], 3)
            self.assertEqual(spec["entries_with_non_cadence_defect"], 3)
            self.assertEqual(
                spec["defects_by_type"],
                {
                    "candidate_unregistered_spec": 1,
                    "deleted_status": 1,
                    "missing_callable_endpoint": 1,
                    "missing_source_declared_updated_at": 1,
                    "missing_update_cadence": 2,
                    "zero_operations": 2,
                },
            )
            self.assertEqual(
                spec["defects_by_api_type"],
                {
                    "LINK": {"deleted_status": 1, "zero_operations": 1},
                    "REST": {"missing_callable_endpoint": 1, "missing_update_cadence": 1},
                    "candidate": {
                        "candidate_unregistered_spec": 1,
                        "missing_source_declared_updated_at": 1,
                        "missing_update_cadence": 1,
                        "zero_operations": 1,
                    },
                },
            )


if __name__ == "__main__":
    unittest.main()
