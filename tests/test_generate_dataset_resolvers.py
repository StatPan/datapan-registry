#!/usr/bin/env python3
"""Deterministic unit tests for scripts/generate-dataset-resolvers.py and v1 schema."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import tempfile
import unittest

import jsonschema


ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/generate-dataset-resolvers.py"
SCHEMA_PATH = ROOT / "schemas/datapan.dataset-resolver.v1.schema.json"
MANIFEST_PATH = ROOT / "reports/data-go-kr/operation-manifest.json"

SPEC = importlib.util.spec_from_file_location("generate_dataset_resolvers_under_test", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _sample_manifest() -> dict:
    return {
        "schema_version": "datapan.data-go-kr-operation-manifest.v1",
        "source_snapshot": {
            "path": "data/data-go-kr.registry.json",
            "bytes": 123,
            "sha256": "a" * 64,
        },
        "operations": [
            {
                "operation_id": "b" * 64,
                "protocol": "REST",
                "provenance": {
                    "provider": "data.go.kr",
                    "dataset_id": "15084084",
                    "operation_name": "단기예보조회",
                },
                "transport": {
                    "endpoint": "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst",
                    "method": "GET",
                },
                "requirements": {
                    "auth_parameter_names": ["serviceKey"],
                    "approval_parameter_names": ["base_date", "base_time"],
                },
            },
            {
                "operation_id": "c" * 64,
                "protocol": "REST",
                "provenance": {
                    "provider": "data.go.kr",
                    "dataset_id": "15000001",
                    "operation_name": "비상업조회",
                },
                "transport": {
                    "endpoint": "https://apis.data.go.kr/example/nc",
                    "method": "GET",
                },
                "requirements": {
                    "auth_parameter_names": ["serviceKey"],
                    "approval_parameter_names": [],
                },
            },
        ],
    }


class GenerateDatasetResolversTest(unittest.TestCase):
    def test_classify_distribution_policy_is_fail_closed(self) -> None:
        self.assertEqual(MODULE.classify_distribution_policy("data.go.kr", None), "byo_local_only")
        self.assertEqual(
            MODULE.classify_distribution_policy(
                "data.go.kr",
                {"commercial_ok": True, "third_party_rights": True, "license_code": "kogl_1"},
            ),
            "byo_local_only",
        )
        for restricted in ("kogl_2", "kogl_4", "cc_by_nc_sa"):
            self.assertEqual(
                MODULE.classify_distribution_policy(
                    "data.go.kr",
                    {"commercial_ok": True, "third_party_rights": False, "license_code": restricted},
                ),
                "byo_local_only",
            )
        self.assertEqual(
            MODULE.classify_distribution_policy(
                "portal.koreaconnect.kr",
                {"commercial_ok": True, "third_party_rights": False, "license_code": "kogl_1"},
            ),
            "byo_local_only",
        )
        self.assertEqual(
            MODULE.classify_distribution_policy(
                "data.go.kr",
                {"commercial_ok": True, "third_party_rights": False, "license_code": "kogl_1"},
            ),
            "hosted_pack_ok",
        )

    def test_generate_validate_and_check_roundtrip(self) -> None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            manifest_path = tmp_path / "operation-manifest.json"
            rights_path = tmp_path / "source-rights.json"
            out_dir = tmp_path / "resolvers"

            manifest_path.write_text(json.dumps(_sample_manifest()), encoding="utf-8")
            rights_path.write_text(
                json.dumps(
                    {
                        "schema_version": "datapan.source-rights.v1",
                        "entries": [
                            {
                                "spec_id": "15084084",
                                "provider": "data.go.kr",
                                "commercial_ok": True,
                                "derivative_ok": True,
                                "third_party_rights": False,
                                "license_code": "kogl_1",
                                "observed_at": "2026-12-10T00:00:00Z",
                            },
                            {
                                "spec_id": "15000001",
                                "provider": "data.go.kr",
                                "commercial_ok": False,
                                "derivative_ok": False,
                                "third_party_rights": False,
                                "license_code": "kogl_2",
                                "observed_at": "2026-12-10T00:00:00Z",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            rc = MODULE.main(
                [
                    "--operation-manifest",
                    str(manifest_path),
                    "--source-rights",
                    str(rights_path),
                    "--output-dir",
                    str(out_dir),
                    "--validate",
                ]
            )
            self.assertEqual(rc, 0)

            payload_ok = json.loads((out_dir / "datasets/15084084.json").read_text(encoding="utf-8"))
            payload_nc = json.loads((out_dir / "datasets/15000001.json").read_text(encoding="utf-8"))
            jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(payload_ok)
            jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(payload_nc)
            self.assertEqual(payload_ok["distribution_policy"], "hosted_pack_ok")
            self.assertEqual(payload_nc["distribution_policy"], "byo_local_only")

            rc_check = MODULE.main(
                [
                    "--operation-manifest",
                    str(manifest_path),
                    "--source-rights",
                    str(rights_path),
                    "--output-dir",
                    str(out_dir),
                    "--check",
                ]
            )
            self.assertEqual(rc_check, 0)

            (out_dir / "datasets/15084084.json").write_text("{}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "payload drift"):
                MODULE.main(
                    [
                        "--operation-manifest",
                        str(manifest_path),
                        "--source-rights",
                        str(rights_path),
                        "--output-dir",
                        str(out_dir),
                        "--check",
                    ]
                )

    def test_targeted_real_manifest_dataset_15084084_is_compact_and_valid(self) -> None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = pathlib.Path(tmp) / "resolvers"
            rc = MODULE.main(
                [
                    "--operation-manifest",
                    str(MANIFEST_PATH),
                    "--output-dir",
                    str(out_dir),
                    "--dataset-id",
                    "15084084",
                    "--validate",
                ]
            )
            self.assertEqual(rc, 0)
            target_file = out_dir / "datasets/15084084.json"
            raw = target_file.read_bytes()
            self.assertLess(len(raw), 4096)
            parsed = json.loads(raw.decode("utf-8"))
            jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(parsed)
            self.assertEqual(parsed["dataset_id"], "15084084")
            self.assertEqual(parsed["distribution_policy"], "byo_local_only")
            self.assertTrue(any("apis.data.go.kr" in op["endpoint"] for op in parsed["operations"]))


if __name__ == "__main__":
    unittest.main()
