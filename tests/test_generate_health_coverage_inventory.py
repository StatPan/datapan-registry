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
    def test_build_inventory_cadence_schema_nospec_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sources_dir = root / "sources"
            sources_dir.mkdir()
            (sources_dir / "data_go_kr.json").write_text(
                json.dumps({"source_id": "data_go_kr", "provider": "data.go.kr", "status": "active"}),
                encoding="utf-8",
            )
            (sources_dir / "kosis.json").write_text(
                json.dumps(
                    {
                        "source_id": "kosis",
                        "provider": "KOSIS",
                        "status": "candidate",
                        "references": {"last_reviewed_at": "2026-06-29"},
                        "catalogue": {"update_cadence": "source-dependent"},
                    }
                ),
                encoding="utf-8",
            )
            reg_path = root / "registry.json"
            reg_path.write_text(
                json.dumps(
                    [
                        {
                            "id": "15000001",
                            "title": "테스트 REST (선언주기+스키마)",
                            "organization": "기관A",
                            "operations": [
                                {
                                    "name": "op1",
                                    "endpoint": "https://api.example.com/v1/op1",
                                    "response_params": [{"name": "resultCode"}],
                                },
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
                            "title": "테스트 LINK (스냅샷주기+무스펙)",
                            "organization": "기관B",
                            "operations": [],
                            "source": {
                                "raw": {
                                    "api_type": "LINK",
                                    "updated_at": "2026-11-01",
                                    "is_list_deleted": "N",
                                }
                            },
                        },
                        {
                            "id": "15000003",
                            "title": "테스트 REST (추정주기+채울수있는스키마누락)",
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
                        {
                            "id": "15000004",
                            "title": "테스트 LINK (스키마채우기불가)",
                            "organization": "기관D",
                            "operations": [{"name": "link_op", "endpoint": "https://example.org/doc"}],
                            "source": {
                                "raw": {
                                    "api_type": "LINK",
                                    "updated_at": "2026-09-01",
                                    "is_list_deleted": "N",
                                }
                            },
                        },
                        {
                            "id": "15000005",
                            "title": "테스트 삭제 API",
                            "organization": "기관E",
                            "operations": [],
                            "source": {
                                "raw": {
                                    "api_type": "REST",
                                    "updated_at": "2025-01-01",
                                    "is_list_deleted": "Y",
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
            snapshot_path = root / "cadence-snapshot.json"
            snapshot_path.write_text(
                json.dumps(
                    {
                        "schema_version": "datapan.cadence-snapshot.v1",
                        "snapshot_version": "2026.12.23-cadence-v1",
                        "generated_at": "2026-12-23T05:33:26Z",
                        "source_runs": ["51227414599"],
                        "entries": {
                            "15000002": {
                                "update_cycle": "일간",
                                "modified_at": "2026-12-10",
                                "observed_at": "2026-12-23T03:00:00Z",
                            }
                        },
                    }
                ),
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
                cadence_snapshot_path=snapshot_path,
                source_rights_path=rights_path,
                registry_recorded_at="2026-12-21T01:54:52+09:00",
            )
            inv2 = MOD.build_inventory(
                sources_dir=sources_dir,
                registry_path=reg_path,
                clearance_path=clearance_path,
                probe_catalog_path=probe_path,
                cadence_snapshot_path=snapshot_path,
                source_rights_path=rights_path,
                registry_recorded_at="2026-12-21T01:54:52+09:00",
            )
            self.assertEqual(inv1, inv2)
            self.assertEqual(inv1["inventory_version"], "2026.12.23-cadence-v1")
            self.assertEqual(inv1["cadence_enrichment"]["version"], "2026.12.23-cadence-v1")
            self.assertEqual(inv1["cadence_enrichment"]["source_runs"], ["51227414599"])
            self.assertEqual(inv1["cadence_enrichment"]["declared_count"], 2)
            self.assertEqual(inv1["cadence_enrichment"]["inferred_count"], 4)
            self.assertEqual(inv1["registry_recorded_at"], "2026-12-20T16:54:52Z")

            by_id = {e["id"]: e for e in inv1["entries"]}

            # 15000001: source-declared monthly + schema present
            e1 = by_id["data_go_kr:15000001"]
            self.assertEqual(e1["update_cadence"], "월간")
            self.assertEqual(e1["cadence_normalized"], "monthly")
            self.assertEqual(e1["cadence_days"], 30)
            self.assertEqual(e1["cadence_source"], "source_declared")
            self.assertFalse(e1["cadence_is_inferred"])
            self.assertEqual(e1["response_schema_status"], "present")
            self.assertEqual(e1["no_spec_classification"], "has_spec")
            self.assertEqual(e1["sweep_eligibility"], "eligible")
            self.assertIsNone(e1["exclusion_reason"])
            self.assertTrue(e1["spec_ready"])

            # 15000002: --source-rights overrides snapshot (quarterly beats daily) + unregistered LINK no_spec
            e2 = by_id["data_go_kr:15000002"]
            self.assertEqual(e2["update_cadence"], "분기")
            self.assertEqual(e2["cadence_normalized"], "quarterly")
            self.assertEqual(e2["cadence_days"], 90)
            self.assertEqual(e2["cadence_source"], "source_declared")
            self.assertFalse(e2["cadence_is_inferred"])
            self.assertEqual(e2["source_declared_updated_at"], "2026-12-15")
            self.assertEqual(e2["response_schema_status"], "missing_no_spec")
            self.assertEqual(e2["no_spec_classification"], "unregistered_link")
            self.assertEqual(e2["sweep_eligibility"], "eligible")

            # 15000003: inferred REST realtime + fillable missing schema + missing_callable_endpoint
            e3 = by_id["data_go_kr:15000003"]
            self.assertEqual(e3["update_cadence"], "추정:실시간")
            self.assertEqual(e3["cadence_normalized"], "realtime")
            self.assertEqual(e3["cadence_days"], 1)
            self.assertEqual(e3["cadence_source"], "inferred_by_type")
            self.assertTrue(e3["cadence_is_inferred"])
            self.assertEqual(e3["response_schema_status"], "missing_fillable")
            self.assertIn("missing_callable_endpoint", e3["spec_defects"])
            self.assertNotIn("missing_update_cadence", e3["spec_defects"])

            # 15000004: LINK unfillable missing schema
            e4 = by_id["data_go_kr:15000004"]
            self.assertEqual(e4["response_schema_status"], "missing_unfillable_link")
            self.assertTrue(e4["cadence_is_inferred"])

            # 15000005: deleted entry classified non-destructively
            e5 = by_id["data_go_kr:15000005"]
            self.assertEqual(e5["status"], "deleted")
            self.assertEqual(e5["no_spec_classification"], "deleted")
            self.assertEqual(e5["sweep_eligibility"], "excluded_deleted")
            self.assertEqual(e5["exclusion_reason"], "source_deleted_on_portal")

            # kosis: candidate profile gets references.last_reviewed_at fallback + excluded_candidate
            ek = by_id["kosis"]
            self.assertEqual(ek["source_declared_updated_at"], "2026-06-29")
            self.assertEqual(ek["metadata_reviewed_at"], "2026-06-29")
            self.assertEqual(ek["update_cadence"], "추정:수시")
            self.assertEqual(ek["cadence_days"], 365)
            self.assertEqual(ek["cadence_source"], "inferred_by_type")
            self.assertTrue(ek["cadence_is_inferred"])
            self.assertEqual(ek["no_spec_classification"], "unregistered_candidate")
            self.assertEqual(ek["sweep_eligibility"], "excluded_candidate")
            self.assertEqual(ek["exclusion_reason"], "candidate_source_profile_only")
            self.assertNotIn("missing_source_declared_updated_at", ek["spec_defects"])

            summary = inv1["summary"]
            self.assertEqual(summary["field_fill_rates"]["update_cadence"]["filled"], 6)
            self.assertEqual(summary["cadence_breakdown"]["declared_count"], 2)
            self.assertEqual(summary["cadence_breakdown"]["inferred_count"], 4)
            self.assertEqual(
                summary["schema_completeness"],
                {
                    "present": 1,
                    "present_percent": 16.67,
                    "missing_fillable": 1,
                    "missing_unfillable_link": 1,
                    "missing_no_spec": 3,
                    "total_missing": 5,
                    "missing_percent": 83.33,
                },
            )
            self.assertEqual(
                summary["no_spec_breakdown"],
                {
                    "deleted": 1,
                    "unregistered_candidate": 1,
                    "unregistered_link": 1,
                },
            )
            self.assertEqual(
                summary["sweep_eligibility"],
                {
                    "eligible": 4,
                    "excluded_candidate": 1,
                    "excluded_deleted": 1,
                },
            )


if __name__ == "__main__":
    unittest.main()
