#!/usr/bin/env python3
"""Unit and consumer-contract tests for Datapan Unified API Specs (v1)."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import tempfile
import unittest

from tests.rights_fixture import write_rights, bind_registry, complete_manifest, registry_rows, snapshot
from typing import Any

import jsonschema


ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/build-unified-api-specs.py"
SPEC_SCHEMA_PATH = ROOT / "schemas/datapan.api-spec.v1.schema.json"
INDEX_SCHEMA_PATH = ROOT / "schemas/datapan.api-spec-index.v1.schema.json"

SPEC = importlib.util.spec_from_file_location("build_unified_api_specs_under_test", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def build_generic_request(
    spec: dict[str, Any],
    operation_id: str,
    api_key: str,
    *,
    params: dict[str, Any] | None = None,
    page: int = 1,
    size: int | None = None,
    response_format: str | None = None,
) -> tuple[str, str, dict[str, Any]]:
    """Zero-branch generic request builder driven purely by spec['dialect'] + operation."""
    op = next(
        o
        for ds in spec["datasets"]
        for o in ds["operations"]
        if o["operation_id"] == operation_id
    )
    dialect = spec["dialect"]
    query: dict[str, Any] = dict(op["fixed_params"])
    if dialect["auth"]["location"] == "query" and dialect["auth"]["param_name"]:
        query[dialect["auth"]["param_name"]] = api_key
    paging = dialect["pagination"]
    if paging["kind"] == "page" and paging["page_param"]:
        query[paging["page_param"]] = page
    if paging["kind"] == "page" and paging["size_param"]:
        query[paging["size_param"]] = size if size is not None else paging["default_size"]
    resp = dialect["response"]
    if resp["format_param"]:
        query[resp["format_param"]] = response_format or resp["default_format"]
    if params:
        query.update(params)
    return op["method"], op["endpoint"], query


class UnifiedApiSpecsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.spec_schema = json.loads(SPEC_SCHEMA_PATH.read_text(encoding="utf-8"))
        cls.index_schema = json.loads(INDEX_SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(cls.spec_schema)
        jsonschema.Draft202012Validator.check_schema(cls.index_schema)
        cls.spec_validator = jsonschema.Draft202012Validator(
            cls.spec_schema, format_checker=jsonschema.FormatChecker()
        )
        cls.index_validator = jsonschema.Draft202012Validator(
            cls.index_schema, format_checker=jsonschema.FormatChecker()
        )
        cls.open_assembly = json.loads((ROOT / "specs/v1/open_assembly.spec.json").read_text(encoding="utf-8"))
        cls.law_go_kr = json.loads((ROOT / "specs/v1/law_go_kr.spec.json").read_text(encoding="utf-8"))

    def test_checked_in_open_assembly_spec_invariants(self) -> None:
        self.spec_validator.validate(self.open_assembly)
        datasets = self.open_assembly["datasets"]
        self.assertEqual(len(datasets), 274)
        hosted = [d for d in datasets if d["distribution_policy"] == "hosted_pack_ok"]
        byo = [d for d in datasets if d["distribution_policy"] == "byo_local_only"]
        # open_assembly is clearance_status=unreviewed in policy/source-legal-clearance.v1.json,
        # so all 274 datasets resolve fail-closed to byo_local_only while preserving observed rights.
        self.assertEqual(len(hosted), 0)
        self.assertEqual(len(byo), 274)
        self.assertEqual(sum(1 for d in datasets if d["rights"]["license_code"] == "kogl_1"), 273)
        self.assertEqual(sum(1 for d in datasets if d["rights"]["license_code"] == "kogl_2"), 1)
        for ds in datasets:
            op = ds["operations"][0]
            self.assertEqual(op["response_hint"]["item_key"], "row")
            req_names = {p["name"].lower() for p in op["request_params"]}
            self.assertTrue(req_names.isdisjoint({"key", "type", "pindex", "psize"}))
            for p in op["request_params"]:
                self.assertIn(p["type"], {"string", "integer", "number", "boolean", "date", "enum", "unknown"})

    def test_checked_in_law_go_kr_spec_invariants(self) -> None:
        self.spec_validator.validate(self.law_go_kr)
        datasets = self.law_go_kr["datasets"]
        ops = [op for ds in datasets for op in ds["operations"]]
        self.assertEqual(len(datasets), 101)
        self.assertEqual(len(ops), 195)
        self.assertTrue(all(ds["distribution_policy"] == "byo_local_only" for ds in datasets))
        for op in ops:
            self.assertTrue(op["endpoint"].startswith("https://www.law.go.kr/DRF/"))
            self.assertNotIn("요청", op["endpoint"])
            req_names = {p["name"].lower() for p in op["request_params"]}
            self.assertTrue(req_names.isdisjoint({"oc", "type", "page", "display", "target"}))

        by_id = {op["operation_id"]: op for op in ops}
        self.assertEqual(by_id["admrulListGuide"]["response_hint"]["root_key"], "AdmRulSearch")
        self.assertEqual(by_id["lsEfYdListGuide"]["response_hint"]["root_key"], "LawSearch")
        self.assertEqual(by_id["mobLsInfoGuide"]["fixed_params"].get("mobileYn"), "Y")
        self.assertEqual(by_id["mobLsInfoGuide"]["fixed_params"].get("target"), "law")

    def test_compile_data_go_kr_fixture_and_archive_determinism(self) -> None:
        manifest = {
            "schema_version": "datapan.data-go-kr-operation-manifest.v1",
            "source_snapshot": {"path": "data/data-go-kr.registry.json", "bytes": 1, "sha256": "a" * 64},
            "operations": [
                {
                    "operation_id": "op-rest-1",
                    "protocol": "REST",
                    "provenance": {
                        "provider": "data.go.kr", "dataset_id": "15084084",
                        "source_system": "data.go.kr",
                        "upstream_operation_key": "단기예보조회", "operation_name": "단기예보조회",
                    },
                    "transport": {"endpoint": "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst", "method": "GET"},
                    "requirements": {"auth_parameter_names": ["serviceKey"], "approval_parameter_names": ["base_date"]},
                },
                {
                    "operation_id": "op-soap-1",
                    "protocol": "SOAP",
                    "provenance": {
                        "provider": "data.go.kr", "dataset_id": "15084085",
                        "source_system": "data.go.kr",
                        "upstream_operation_key": "비누조회", "operation_name": "비누조회",
                    },
                    "transport": {"endpoint": "https://apis.data.go.kr/soap/Service", "method": None},
                    "requirements": {"auth_parameter_names": ["serviceKey"], "approval_parameter_names": []},
                },
            ],
        }
        registry = [
            {
                "id": "15084084",
                "title": "기상청 단기예보 조회서비스",
                "description": "동네예보 정보 조회",
                "organization": "기상청",
                "source_category": "과학기술",
                "provider": "data.go.kr",
                "source": {"url": "https://www.data.go.kr/data/15084084/openapi.do"},
                "operations": [
                    {
                        "name": "단기예보조회",
                        "request_params": [
                            {"name": "serviceKey", "label": "인증키"},
                            {"name": "base_date", "label": "발표일자"},
                            {"name": "nx", "label": "예보지점 X 좌표"},
                        ],
                        "response_params": [{"name": "fcstValue", "label": "예보 값"}],
                    }
                ],
            },
            {"id": "15084085", "provider": "data.go.kr", "operations": [{"name": "비누조회"}]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            specs_dir = root / "specs"
            specs_dir.mkdir()
            for name in ("open_assembly.spec.json", "law_go_kr.spec.json"):
                (specs_dir / name).write_text((ROOT / "specs/v1" / name).read_text(encoding="utf-8"), encoding="utf-8")
            m_path = root / "operation-manifest.json"
            r_path = root / "registry.json"
            for row, source in zip(registry, registry_rows(manifest), strict=True):
                row.setdefault("source", {}).update(source["source"])
                row["operations"][0] = source["operations"][0] | row["operations"][0]
            manifest = complete_manifest(manifest, registry)
            m_path.write_text(json.dumps(manifest), encoding="utf-8")
            r_path.write_text(json.dumps(registry), encoding="utf-8")
            bind_registry(m_path, r_path)

            archive_dir = root / "archives"
            index_payload = MODULE.build_archives(
                specs_dir,
                archive_dir,
                spec_validator=self.spec_validator,
                index_validator=self.index_validator,
                generated_at="2026-12-16T00:00:00Z",
                operation_manifest=m_path,
                registry_path=r_path,
                check_only=False,
            )
            self.assertEqual([s["source_id"] for s in index_payload["sources"]], ["data_go_kr", "law_go_kr", "open_assembly"])
            MODULE.build_archives(
                specs_dir,
                archive_dir,
                spec_validator=self.spec_validator,
                index_validator=self.index_validator,
                generated_at="2026-12-16T00:00:00Z",
                operation_manifest=m_path,
                registry_path=r_path,
                check_only=True,
            )

            compiled = MODULE.compile_data_go_kr(m_path, r_path, "2026-12-16T00:00:00Z")
            self.spec_validator.validate(compiled)
            soap_ds = next(d for d in compiled["datasets"] if d["dataset_id"] == "15084085")
            self.assertEqual(soap_ds["operations"][0]["method"], "POST")

            # Generic zero-branch consumer builds exact requests across all 3 dialects.
            m1, u1, q1 = build_generic_request(self.open_assembly, "BILLRCP", "asm-key", params={"AGE": "22"}, page=2)
            self.assertEqual(m1, "GET")
            self.assertEqual(u1, "https://open.assembly.go.kr/portal/openapi/BILLRCP")
            self.assertEqual(q1, {"KEY": "asm-key", "pIndex": 2, "pSize": 100, "Type": "json", "AGE": "22"})

            m2, u2, q2 = build_generic_request(self.law_go_kr, "lsEfYdListGuide", "user-oc", params={"query": "민법"})
            self.assertEqual(m2, "GET")
            self.assertEqual(u2, "https://www.law.go.kr/DRF/lawSearch.do")
            self.assertEqual(q2, {"target": "eflaw", "OC": "user-oc", "page": 1, "display": 20, "type": "xml", "query": "민법"})

            m3, u3, q3 = build_generic_request(compiled, manifest["operations"][0]["operation_id"], "dgk-key", params={"base_date": "20261216", "nx": 60})
            self.assertEqual(m3, "GET")
            self.assertEqual(u3, "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst")
            self.assertEqual(
                q3,
                {"serviceKey": "dgk-key", "pageNo": 1, "numOfRows": 10, "resultType": "json", "base_date": "20261216", "nx": 60},
            )

    def test_classify_distribution_policy_requires_allowlisted_explicit_rights(self) -> None:
        base = {
            "commercial_ok": True,
            "derivative_ok": True,
            "third_party_rights": False,
            "license_code": "kogl_1",
        }
        self.assertEqual(MODULE.classify_distribution_policy("data.go.kr", None), "byo_local_only")
        for allowed in ("unrestricted", "kogl_1"):
            self.assertEqual(
                MODULE.classify_distribution_policy(
                    "data.go.kr", {**base, "license_code": allowed}
                ),
                "hosted_pack_ok",
                msg=allowed,
            )
        for rejected in (
            None,
            "",
            "   ",
            "missing",
            "other",
            "unknown",
            "COPYRIGHT_ART7",
            "KOGL_1",
            "kogl_0",
            "kogl_2",
            "kogl_3",
            "kogl_4",
            "cc_by_nc_sa",
        ):
            self.assertEqual(
                MODULE.classify_distribution_policy(
                    "data.go.kr", {**base, "license_code": rejected}
                ),
                "byo_local_only",
                msg=repr(rejected),
            )
        for field, value in (
            ("commercial_ok", None),
            ("derivative_ok", None),
            ("derivative_ok", False),
            ("third_party_rights", None),
            ("third_party_rights", True),
        ):
            self.assertEqual(
                MODULE.classify_distribution_policy(
                    "data.go.kr", {**base, field: value}
                ),
                "byo_local_only",
                msg=f"{field}={value!r}",
            )

    def test_hosted_schema_requires_explicit_safe_rights(self) -> None:
        base = json.loads(json.dumps(self.open_assembly))
        base["datasets"][0]["distribution_policy"] = "hosted_pack_ok"
        base["datasets"][0]["rights"] = {
            "commercial_ok": True,
            "derivative_ok": True,
            "third_party_rights": False,
            "license_code": "kogl_1",
            "observed_at": "2026-12-27T00:00:00Z",
            "fetch_status": "ok",
            "is_free": True,
        }
        self.spec_validator.validate(base)
        for field in ("fetch_status", "is_free", "observed_at"):
            with self.subTest(missing=field):
                bad = json.loads(json.dumps(base))
                del bad["datasets"][0]["rights"][field]
                with self.assertRaises(jsonschema.ValidationError):
                    self.spec_validator.validate(bad)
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
            ("fetch_status", "error"),
            ("is_free", False),
            ("commercial_ok", None),
            ("derivative_ok", None),
            ("third_party_rights", None),
        )
        for field, value in mutations:
            with self.subTest(field=field, value=value):
                bad = json.loads(json.dumps(base))
                bad["datasets"][0]["rights"][field] = value
                with self.assertRaises(jsonschema.ValidationError):
                    self.spec_validator.validate(bad)

    def test_source_clearance_gates_hosted_policy_fail_closed(self) -> None:
        rights = {
            "commercial_ok": True,
            "derivative_ok": True,
            "third_party_rights": False,
            "license_code": "kogl_1",
            "observed_at": "2026-12-27T00:00:00Z",
        }
        self.assertEqual(MODULE.classify_distribution_policy("data_go_kr", rights), "hosted_pack_ok")
        for source_id in ("open_assembly", "law_go_kr", "unknown_source"):
            self.assertEqual(
                MODULE.classify_distribution_policy(source_id, rights), "byo_local_only", msg=source_id
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            source_dir = root / "assembly"
            source_dir.mkdir()
            (source_dir / "all_apis.json").write_text(
                json.dumps(
                    {
                        "OPENSRVAPI": [
                            None,
                            {
                                "row": [
                                    {
                                        "INF_ID": "X1",
                                        "SRV_URL": "https://open.assembly.go.kr/x",
                                        "LOAD_DTTM": "2026-12-27",
                                        "INF_NM": "fixture",
                                        "CCL_NM": "출처표시",
                                    }
                                ]
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (source_dir / "X1.json").write_text(
                json.dumps(
                    {
                        "endpoint_url": "https://open.assembly.go.kr/X1",
                        "endpoint": "X1",
                        "request_params": [],
                        "response_fields": [],
                    }
                ),
                encoding="utf-8",
            )
            payload = MODULE.import_open_assembly(source_dir, "2026-12-27T00:00:00Z")
            self.spec_validator.validate(payload)
            dataset = payload["datasets"][0]
            self.assertEqual(dataset["rights"]["license_code"], "kogl_1")
            self.assertEqual(dataset["distribution_policy"], "byo_local_only")
            malformed = root / "malformed.json"
            malformed.write_text("{}\n", encoding="utf-8")
            self.assertEqual(
                MODULE.classify_distribution_policy("data_go_kr", rights, clearance_path=malformed),
                "byo_local_only",
            )

    def test_compile_data_go_kr_fail_closed_source_rights_whitelist(self) -> None:
        manifest = {
            "schema_version": "datapan.data-go-kr-operation-manifest.v1",
            "source_snapshot": {"path": "data/data-go-kr.registry.json", "bytes": 1, "sha256": "a" * 64},
            "operations": [
                {
                    "operation_id": f"op-{idx}",
                    "protocol": "REST",
                    "provenance": {
                        "provider": "data.go.kr", "dataset_id": ds_id,
                        "source_system": "data.go.kr",
                        "upstream_operation_key": f"key-{idx}", "operation_name": f"op_{idx}",
                    },
                    "transport": {"endpoint": f"https://apis.data.go.kr/test/{ds_id}", "method": "GET"},
                    "requirements": {"auth_parameter_names": ["serviceKey"], "approval_parameter_names": []},
                }
                for idx, ds_id in enumerate(
                    ["1001", "1002", "1003", "1004", "1005", "1006"],
                    start=1,
                )
            ],
        }
        registry = [{"id": str(i), "title": f"ds-{i}", "provider": "data.go.kr",
                     "operations": [{"name": f"op_{i - 1000}"}]} for i in range(1001, 1007)]
        source_rights = {
            "schema_version": "datapan.source-rights.v1",
            "entries": [
                {
                    "spec_id": "1001",
                    "commercial_ok": True,
                    "derivative_ok": True,
                    "third_party_rights": False,
                    "license_code": "kogl_1",
                    "observed_at": "2026-12-16T00:00:00Z",
                },
                {
                    "spec_id": "1002",
                    "commercial_ok": False,
                    "derivative_ok": True,
                    "third_party_rights": False,
                    "license_code": "kogl_2",
                    "observed_at": "2026-12-16T00:00:00Z",
                },
                {
                    "spec_id": "1003",
                    "commercial_ok": False,
                    "derivative_ok": False,
                    "third_party_rights": False,
                    "license_code": "kogl_4",
                    "observed_at": "2026-12-16T00:00:00Z",
                },
                {
                    "spec_id": "1004",
                    "commercial_ok": True,
                    "derivative_ok": True,
                    "third_party_rights": True,
                    "license_code": "kogl_1",
                    "observed_at": "2026-12-16T00:00:00Z",
                },
                {
                    "spec_id": "1005",
                    "provider": "portal.koreaconnect.kr",
                    "commercial_ok": True,
                    "derivative_ok": True,
                    "third_party_rights": False,
                    "license_code": "kogl_1",
                    "observed_at": "2026-12-16T00:00:00Z",
                },
                # 1006 intentionally omitted -> fail-closed byo_local_only
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            specs_dir = root / "specs"
            specs_dir.mkdir()
            (specs_dir / "open_assembly.spec.json").write_text(
                (ROOT / "specs/v1/open_assembly.spec.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            m_path = root / "operation-manifest.json"
            r_path = root / "registry.json"
            sr_path = root / "source-rights.json"
            for row, source in zip(registry, registry_rows(manifest), strict=True):
                row.update(source)
            manifest = complete_manifest(manifest, registry)
            m_path.write_text(json.dumps(manifest), encoding="utf-8")
            r_path.write_text(json.dumps(registry), encoding="utf-8")
            bind_registry(m_path, r_path)
            write_rights(sr_path, json.dumps(snapshot(source_rights["entries"])), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "conflicting rights provider"):
                MODULE.compile_data_go_kr(m_path, r_path, "2026-12-16T00:00:00Z", source_rights_path=sr_path)
            # Retry with consistent provenance but an explicitly restricted license.
            source_rights["entries"][-1].update(provider="data.go.kr", license_code="kogl_3")
            write_rights(sr_path, json.dumps(snapshot(source_rights["entries"])), encoding="utf-8")
            compiled = MODULE.compile_data_go_kr(
                m_path, r_path, "2026-12-16T00:00:00Z", source_rights_path=sr_path
            )
            self.spec_validator.validate(compiled)
            by_id = {ds["dataset_id"]: ds for ds in compiled["datasets"]}
            self.assertEqual(by_id["1001"]["distribution_policy"], "hosted_pack_ok")
            for restricted_id in ("1002", "1003", "1004", "1005", "1006"):
                self.assertEqual(by_id[restricted_id]["distribution_policy"], "byo_local_only")

            archive_dir = root / "archives"
            index_payload = MODULE.build_archives(
                specs_dir,
                archive_dir,
                spec_validator=self.spec_validator,
                index_validator=self.index_validator,
                generated_at="2026-12-16T00:00:00Z",
                operation_manifest=m_path,
                registry_path=r_path,
                source_rights=sr_path,
                check_only=False,
            )
            dgk_entry = next(s for s in index_payload["sources"] if s["source_id"] == "data_go_kr")
            self.assertEqual(dgk_entry["hosted_pack_ok_count"], 1)
            self.assertEqual(dgk_entry["byo_local_only_count"], 5)


if __name__ == "__main__":
    unittest.main()
