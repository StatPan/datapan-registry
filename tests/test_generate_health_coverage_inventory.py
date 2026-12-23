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
    def test_build_inventory_exposes_coverage_gap_and_is_deterministic(self) -> None:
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
                            "operations": [{"name": "op1"}, {"name": "op2"}],
                            "source": {"raw": {"update_cycle": "월간", "updated_at": "2026-12-01", "is_list_deleted": "N"}},
                        },
                        {
                            "id": "15000002",
                            "title": "테스트 API 2",
                            "organization": "기관B",
                            "operations": [{"name": "op1"}],
                            "source": {"raw": {"updated_at": "2026-11-01", "is_list_deleted": "Y"}},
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

            inv1 = MOD.build_inventory(
                sources_dir=sources_dir,
                registry_path=reg_path,
                clearance_path=clearance_path,
                probe_catalog_path=probe_path,
            )
            inv2 = MOD.build_inventory(
                sources_dir=sources_dir,
                registry_path=reg_path,
                clearance_path=clearance_path,
                probe_catalog_path=probe_path,
            )
            self.assertEqual(inv1, inv2)
            self.assertEqual(inv1["summary"]["total_registered_entries"], 3)
            self.assertEqual(inv1["summary"]["health_probed_entries"], 1)
            self.assertEqual(inv1["summary"]["unprobed_entries"], 2)
            self.assertAlmostEqual(inv1["summary"]["health_coverage_percent"], 33.3333)
            by_id = {e["id"]: e for e in inv1["entries"]}
            self.assertEqual(by_id["data_go_kr:15000001"]["public_scope"], "cleared_whitelist:unrestricted,kogl_1")
            self.assertTrue(by_id["data_go_kr:15000001"]["health_probed"])
            self.assertEqual(by_id["data_go_kr:15000002"]["status"], "deleted")
            self.assertFalse(by_id["data_go_kr:15000002"]["health_probed"])
            self.assertEqual(by_id["kosis"]["public_scope"], "unreviewed_byo_local")
            self.assertEqual(by_id["kosis"]["status"], "candidate")


if __name__ == "__main__":
    unittest.main()
