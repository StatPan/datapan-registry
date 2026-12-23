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
    def test_build_inventory_separates_candidates_tracks_replacements_urls_and_gates(self) -> None:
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
                            "id": "15001189",
                            "title": "테스트 REST (공백URL)",
                            "organization": "기관C",
                            "operations": [{"name": "op_ws", "endpoint": "http://data.jeju.go.kr/rest/ jejurest"}],
                            "source": {
                                "raw": {
                                    "api_type": "REST",
                                    "update_cycle": "일간",
                                    "updated_at": "2026-10-01",
                                    "is_list_deleted": "N",
                                }
                            },
                        },
                        {
                            "id": "3043385",
                            "title": "테스트 삭제 API (대체있음)",
                            "organization": "한국소비자원",
                            "operations": [{"name": "old_op", "endpoint": "http://openapi.price.go.kr/old"}],
                            "source": {
                                "raw": {
                                    "api_type": "REST",
                                    "update_cycle": "일간",
                                    "updated_at": "2026-01-20",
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
            replacements_path = root / "replacements.json"
            replacements_path.write_text(
                json.dumps(
                    {
                        "datasets": {
                            "3043385": {
                                "replacement_dataset_id": "data_go_kr:15158701",
                                "status": "replaced",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            inv = MOD.build_inventory(
                sources_dir=sources_dir,
                registry_path=reg_path,
                clearance_path=clearance_path,
                probe_catalog_path=probe_path,
                cadence_snapshot_path=snapshot_path,
                deleted_replacements_path=replacements_path,
                registry_recorded_at="2026-12-21T01:54:52+09:00",
            )
            # Candidate source is separated out of dataset entries[].
            self.assertEqual(len(inv["entries"]), 4)
            self.assertEqual(len(inv["candidate_sources"]), 1)
            self.assertEqual(inv["candidate_sources"][0]["id"], "kosis")
            self.assertEqual(inv["candidate_sources"][0]["sweep_eligibility"], "excluded_candidate")
            self.assertEqual(inv["candidate_sources"][0]["metadata_reviewed_at"], "2026-06-29")
            self.assertEqual(inv["summary"]["candidate_sources_count"], 1)
            self.assertEqual(inv["summary"]["total_registered_entries"], 4)

            by_id = {e["id"]: e for e in inv["entries"]}
            self.assertNotIn("kosis", by_id)
            self.assertEqual(by_id["data_go_kr:15001189"]["url_defects"], ["whitespace_in_url"])
            self.assertEqual(by_id["data_go_kr:3043385"]["replacement_dataset_id"], "data_go_kr:15158701")
            self.assertEqual(by_id["data_go_kr:3043385"]["replacement_status"], "replaced")
            self.assertEqual(by_id["data_go_kr:3043385"]["sweep_eligibility"], "excluded_deleted")
            self.assertEqual(
                inv["summary"]["url_defect_breakdown"],
                {"whitespace_in_url": {"dataset_count": 1, "dataset_ids": ["data_go_kr:15001189"]}},
            )

            # Coded pass/fail gates pass on clean inventory.
            self.assertEqual(MOD.assert_inventory_gates(inv, require_cadence_snapshot=True), [])

            # Coded pass/fail gates fail loudly when candidate leaks or replacement policy is missing.
            bad_inv = json.loads(json.dumps(inv))
            bad_inv["entries"].append({"id": "kosis", "status": "candidate"})
            bad_inv["entries"][0]["status"] = "deleted"
            bad_inv["entries"][0]["sweep_eligibility"] = "eligible"
            bad_inv["entries"][0]["replacement_status"] = None
            bad_inv["summary"]["field_fill_rates"]["update_cadence"]["empty"] = 1
            failures = MOD.assert_inventory_gates(bad_inv, require_cadence_snapshot=True)
            self.assertGreaterEqual(len(failures), 4)


if __name__ == "__main__":
    unittest.main()
