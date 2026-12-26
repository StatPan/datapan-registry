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
        def rights(**overrides):
            value = {
                "commercial_ok": True,
                "derivative_ok": True,
                "third_party_rights": False,
                "license_code": "kogl_1",
            }
            value.update(overrides)
            return value

        self.assertEqual(MODULE.classify_distribution_policy("data.go.kr", None), "byo_local_only")
        self.assertEqual(
            MODULE.classify_distribution_policy(
                "data.go.kr",
                rights(third_party_rights=True),
            ),
            "byo_local_only",
        )
        for restricted in ("kogl_2", "kogl_3", "kogl_4", "cc_by_nc_sa"):
            self.assertEqual(
                MODULE.classify_distribution_policy(
                    "data.go.kr",
                    rights(license_code=restricted),
                ),
                "byo_local_only",
            )
        for missing_or_unknown in (
            None,
            "",
            "   ",
            "missing",
            "other",
            "unknown",
            "COPYRIGHT_ART7",
            "KOGL_1",
        ):
            self.assertEqual(
                MODULE.classify_distribution_policy(
                    "data.go.kr",
                    rights(license_code=missing_or_unknown),
                ),
                "byo_local_only",
                msg=missing_or_unknown,
            )
        for field, value in (
            ("commercial_ok", None),
            ("commercial_ok", "true"),
            ("derivative_ok", None),
            ("derivative_ok", False),
            ("third_party_rights", None),
        ):
            self.assertEqual(
                MODULE.classify_distribution_policy(
                    "data.go.kr",
                    rights(**{field: value}),
                ),
                "byo_local_only",
                msg=f"{field}={value!r}",
            )
        self.assertEqual(
            MODULE.classify_distribution_policy(
                "portal.koreaconnect.kr",
                rights(),
            ),
            "byo_local_only",
        )
        for allowed in ("unrestricted", "kogl_0", "kogl_1"):
            self.assertEqual(
                MODULE.classify_distribution_policy(
                    "data.go.kr",
                    rights(license_code=allowed),
                ),
                "hosted_pack_ok",
                msg=allowed,
            )

    def test_schema_rejects_hosted_policy_with_missing_or_unverified_rights(self) -> None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        dataset_bytes, _ = MODULE.build_resolver_payloads(
            _sample_manifest(),
            rights_by_dataset={
                "15084084": {
                    "commercial_ok": True,
                    "derivative_ok": True,
                    "third_party_rights": False,
                    "license_code": "kogl_1",
                    "observed_at": "2026-12-27T00:00:00Z",
                }
            },
            schema=schema,
        )
        payload = json.loads(dataset_bytes["datasets/15084084.json"].decode("utf-8"))
        self.assertEqual(payload["distribution_policy"], "hosted_pack_ok")
        validator.validate(payload)
        mutations = (
            ("license_code", None),
            ("license_code", ""),
            ("license_code", "COPYRIGHT_ART7"),
            ("commercial_ok", None),
            ("derivative_ok", None),
            ("third_party_rights", None),
        )
        for field, value in mutations:
            with self.subTest(field=field, value=value):
                bad = json.loads(json.dumps(payload))
                bad["rights"][field] = value
                with self.assertRaises(jsonschema.ValidationError):
                    validator.validate(bad)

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

    def test_deterministic_archive_packaging_and_integrity_checks(self) -> None:
        import tarfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            out1 = root / "r1"
            out2 = root / "r2"
            archive1 = root / "a1" / "dataset-resolvers.tar.gz"
            archive2 = root / "a2" / "dataset-resolvers.tar.gz"

            for out_dir, archive in ((out1, archive1), (out2, archive2)):
                rc = MODULE.main(
                    [
                        "--operation-manifest",
                        str(MANIFEST_PATH),
                        "--output-dir",
                        str(out_dir),
                        "--dataset-id",
                        "15084084",
                        "--dataset-id",
                        "15000480",
                        "--archive",
                        str(archive),
                    ]
                )
                self.assertEqual(rc, 0)

            self.assertEqual(archive1.read_bytes(), archive2.read_bytes())
            self.assertEqual(MODULE.main(["--check-archive", str(archive1)]), 0)

            # Tampering a member payload must fail check_resolver_archive.
            tampered_dir = root / "tampered"
            with tarfile.open(archive1, "r:gz") as tf:
                tf.extractall(tampered_dir, filter="data")
            (tampered_dir / "datasets/15084084.json").write_text('{"tampered":true}', encoding="utf-8")
            tampered_archive = root / "tampered.tar.gz"
            with tarfile.open(tampered_archive, "w:gz") as tf:
                tf.add(tampered_dir / "index.json", arcname="index.json")
                tf.add(tampered_dir / "datasets/15084084.json", arcname="datasets/15084084.json")
                tf.add(tampered_dir / "datasets/15000480.json", arcname="datasets/15000480.json")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                MODULE.check_resolver_archive(tampered_archive)

            # Missing member must also fail check_resolver_archive.
            missing_archive = root / "missing.tar.gz"
            with tarfile.open(missing_archive, "w:gz") as tf:
                tf.add(tampered_dir / "index.json", arcname="index.json")
                tf.add(tampered_dir / "datasets/15084084.json", arcname="datasets/15084084.json")
            with self.assertRaisesRegex(ValueError, "missing member"):
                MODULE.check_resolver_archive(missing_archive)


if __name__ == "__main__":
    unittest.main()
