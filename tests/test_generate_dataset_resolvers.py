#!/usr/bin/env python3
"""Deterministic unit tests for scripts/generate-dataset-resolvers.py and v1 schema."""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
import tarfile
import json
import pathlib
import tempfile
import unittest

from tests.rights_fixture import write_rights, bind_registry, complete_manifest, registry_rows, snapshot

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
                    "source_system": "data.go.kr",
                    "upstream_operation_key": "단기예보조회",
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
                    "source_system": "data.go.kr",
                    "upstream_operation_key": "비상업조회",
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
            "kogl_0",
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
        for allowed in ("unrestricted", "kogl_1"):
            self.assertEqual(
                MODULE.classify_distribution_policy(
                    "data.go.kr",
                    rights(license_code=allowed),
                ),
                "hosted_pack_ok",
                msg=allowed,
            )

    def _check_hosted_schema(self, schema, payload) -> None:
        validator = jsonschema.Draft202012Validator(schema)
        self.assertEqual(payload["distribution_policy"], "hosted_pack_ok")
        validator.validate(payload)
        missing = json.loads(json.dumps(payload))
        del missing["rights"]["observed_at"]
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(missing)
        mutations = (
            ("observed_at", None),
            ("observed_at", ""),
            ("observed_at", "   "),
            ("observed_at", "unknown"),
            ("observed_at", "unverified"),
            ("observed_at", "not-a-timestamp"),
            ("license_code", None),
            ("license_code", ""),
            ("license_code", "COPYRIGHT_ART7"),
            ("license_code", "kogl_0"),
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

            manifest_path.write_text(json.dumps(complete_manifest(_sample_manifest())), encoding="utf-8")
            registry = tmp_path / "registry.json"
            registry.write_text(json.dumps(registry_rows(_sample_manifest())))
            bind_registry(manifest_path, registry)
            write_rights(rights_path,
                json.dumps(snapshot([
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
                ])),
                encoding="utf-8",
            )

            rc = MODULE.main(
                [
                    "--operation-manifest",
                    str(manifest_path),
                    "--registry", str(registry), "--source-rights",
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
            self._check_hosted_schema(schema, payload_ok)
            archive_dir = tmp_path / "archive-input"
            shutil.copytree(out_dir, archive_dir)
            self._check_rehashed_archive(archive_dir, tmp_path / "rights.tar.gz", payload_ok)
            self.assertEqual(payload_nc["distribution_policy"], "byo_local_only")

            rc_check = MODULE.main(
                [
                    "--operation-manifest",
                    str(manifest_path),
                    "--registry", str(registry), "--source-rights",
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
                        "--registry", str(registry), "--source-rights",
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

    def _check_rehashed_archive(self, out_dir, archive, payload) -> None:
        index_file = out_dir / "index.json"
        index = json.loads(index_file.read_bytes())
        ds_id = payload["dataset_id"]
        entry = index["datasets"][ds_id]
        member = out_dir / entry["path"]
        MODULE.package_resolver_archive(out_dir, archive)
        self.assertEqual(MODULE.main(["--check-archive", str(archive)]), 0)
        for key, value in (
            ("license_code", None), ("license_code", ""), ("license_code", "unknown"),
            ("license_code", "kogl_4"), ("third_party_rights", None),
            ("commercial_ok", False), ("observed_at", "unverified"), ("observed_at", "2026-02-30T00:00:00Z"),
        ):
            with self.subTest(archive_field=key, value=value):
                bad = payload | {"rights": payload["rights"] | {key: value}}
                data = json.dumps(bad).encode()
                member.write_bytes(data)
                entry.update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
                index_file.write_text(json.dumps(index), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "invalid resolver schema|invalid observed_at"):
                    MODULE.package_resolver_archive(out_dir, archive)
                with tarfile.open(archive, "w:gz") as tf:
                    tf.add(index_file, arcname="index.json")
                    for path in (out_dir / "datasets").glob("*.json"):
                        tf.add(path, arcname=f"datasets/{path.name}")
                with self.assertRaisesRegex(ValueError, "invalid resolver schema|invalid observed_at"):
                    MODULE.main(["--check-archive", str(archive)])

    def test_deterministic_archive_packaging_and_integrity_checks(self) -> None:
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
