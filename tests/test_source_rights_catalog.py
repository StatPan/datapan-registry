"""Unit tests for datapan.source-rights.v1 schema and generator."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import tempfile
import unittest

import jsonschema

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT / "scripts" / "generate-source-rights-catalog.py"
SCHEMA_PATH = ROOT / "schemas" / "datapan.source-rights.v1.schema.json"


def _load_module():
    spec = importlib.util.spec_from_file_location("generate_source_rights_catalog", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


class SourceRightsCatalogTests(unittest.TestCase):
    def test_classify_license_covers_observed_korean_public_data_patterns(self) -> None:
        cases = [
            (
                "이용허락범위 제한 없음",
                "https://www.data.go.kr/ugs/selectPortalPolicyView.do",
                ("unrestricted", False, True, True),
            ),
            (
                "공공저작물 : 자유이용 (제 0유형)",
                "",
                ("kogl_0", False, True, True),
            ),
            (
                "제3자 권리 포함 : 저작권 표시, 공공저작물 : 출처표시 (제 1유형)",
                "https://www.kogl.or.kr/info/licenseType1.do",
                ("kogl_1", True, True, True),
            ),
            (
                "제3자 권리 포함 : 저작권 표시, 비영리, 공공저작물 : 출처표시 (제 1유형)",
                "https://www.kogl.or.kr/info/licenseType1.do",
                ("kogl_1", True, False, True),
            ),
            (
                "제3자 권리 포함 : 저작권 표시, 비영리, 공공저작물 : 출처표시, 상업적 이용금지 (제 2유형)",
                "https://www.kogl.or.kr/info/licenseType2.do",
                ("kogl_2", True, False, True),
            ),
            (
                "공공저작물 : 출처표시, 변경금지 (제 3유형)",
                "https://www.kogl.or.kr/info/licenseType3.do",
                ("kogl_3", False, True, False),
            ),
            (
                "제3자 권리 포함 : 저작권 표시, 비영리, 변경금지, 공공저작물 : 출처표시, 상업적 이용금지, 변경금지 (제 4유형)",
                "https://www.kogl.or.kr/info/licenseType4.do",
                ("kogl_4", True, False, False),
            ),
            (
                "제3자 권리 포함 : 저작권 표시, 비영리, 동일조건 변경허락, null",
                "",
                ("cc_by_nc_sa", True, False, True),
            ),
            (
                "",
                "",
                ("missing", None, None, None),
            ),
        ]
        for raw, url, expected in cases:
            with self.subTest(raw=raw):
                result = MOD.classify_license(raw, url)
                self.assertEqual(
                    (
                        result["license_code"],
                        result["third_party_rights"],
                        result["commercial_ok"],
                        result["derivative_ok"],
                    ),
                    expected,
                )

    def test_parse_catalog_jsonld_and_schema_validation(self) -> None:
        jsonld_payload = {
            "@context": "https://schema.org",
            "@type": "Dataset",
            "identifier": "15125364",
            "name": "창업진흥원_K-Startup_조회서비스",
            "creator": {"@type": "Organization", "name": "창업진흥원"},
            "isAccessibleForFree": True,
            "dateModified": "2026-11-25",
            "license": {
                "@type": "CreativeWork",
                "name": "이용허락범위 제한 없음",
                "url": "https://www.data.go.kr/ugs/selectPortalPolicyView.do",
            },
            "additionalProperty": [
                {"@type": "PropertyValue", "name": "제공형태", "value": "REST"},
                {"@type": "PropertyValue", "name": "업데이트 주기", "value": "실시간"},
            ],
        }
        entry = MOD.parse_catalog_jsonld(
            "15125364",
            jsonld_payload,
            observed_at="2026-12-08T10:00:00Z",
        )
        not_found = MOD.normalize_observation_record(
            {
                "list_id": "15000017",
                "fetch_status": "not_found",
                "catalog_api_type": "REST",
                "catalog_org_nm": "한국문화관광연구원",
                "catalog_list_title": "관광실태조사서비스",
                "fetched_at": "2026-12-08T10:00:00Z",
            },
            default_observed_at="2026-12-08T10:00:00Z",
        )
        catalog = MOD.build_source_rights_catalog(
            [entry, not_found],
            generated_at="2026-12-08T10:15:00Z",
        )
        jsonschema.validate(instance=catalog, schema=SCHEMA)
        self.assertEqual([e["spec_id"] for e in catalog["entries"]], ["15000017", "15125364"])
        self.assertEqual(catalog["summary"]["fetch_status_counts"], {"not_found": 1, "ok": 1})
        self.assertEqual(catalog["summary"]["license_code_counts"], {"unrestricted": 1})
        self.assertEqual(catalog["summary"]["commercial_ok_counts"], {"true": 1})

    def test_schema_rejects_unknown_license_code(self) -> None:
        bad_catalog = MOD.build_source_rights_catalog(
            [],
            generated_at="2026-12-08T10:15:00Z",
        )
        bad_catalog["entries"].append(
            {
                "spec_id": "999",
                "provider": "data.go.kr",
                "source_url": "https://www.data.go.kr/catalog/999/openapi.json",
                "fetch_status": "ok",
                "license_code": "apache_2",
                "license_raw": "invalid",
                "license_url": "",
                "third_party_rights": False,
                "commercial_ok": True,
                "derivative_ok": True,
                "observed_at": "2026-12-08T10:00:00Z",
            }
        )
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=bad_catalog, schema=SCHEMA)

    def test_cli_builds_and_validates_from_jsonl_fixture(self) -> None:
        rows = [
            {
                "list_id": "15094806",
                "fetch_status": "ok",
                "api_type": "REST",
                "org_nm": "금융위원회",
                "title": "금융위원회_주식시세정보",
                "cost": "무료",
                "update_cycle": "실시간",
                "modified_at": "2026-11-01",
                "license_jsonld": "제3자 권리 포함 : 저작권 표시, 비영리, 변경금지, 공공저작물 : 출처표시, 상업적 이용금지, 변경금지 (제 4유형)",
                "license_url": "https://www.kogl.or.kr/info/licenseType4.do",
                "fetched_at": "2026-12-08T10:00:00Z",
            },
            {
                "list_id": "15002034",
                "fetch_status": "ok",
                "api_type": "LINK",
                "org_nm": "농촌진흥청",
                "title": "농촌진흥청_국가농작물병해충도감정보",
                "cost": "무료",
                "link_url": "http://ncpms.rda.go.kr/npms/OpenApiInfo.np",
                "license_jsonld": "이용허락범위 제한 없음",
                "license_url": "https://www.data.go.kr/ugs/selectPortalPolicyView.do",
                "fetched_at": "2026-12-08T10:00:00Z",
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            in_path = pathlib.Path(tmp) / "obs.jsonl"
            out_path = pathlib.Path(tmp) / "catalog.json"
            in_path.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                encoding="utf-8",
            )
            rc = MOD.main(
                [
                    "--input",
                    str(in_path),
                    "--output",
                    str(out_path),
                    "--generated-at",
                    "2026-12-08T10:15:00Z",
                    "--schema",
                    str(SCHEMA_PATH),
                    "--validate",
                ]
            )
            self.assertEqual(rc, 0)
            written = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(written["entry_count"], 2)
            self.assertEqual(written["summary"]["commercial_ok_counts"], {"false": 1, "true": 1})
            by_id = {e["spec_id"]: e for e in written["entries"]}
            self.assertEqual(by_id["15094806"]["license_code"], "kogl_4")
            self.assertFalse(by_id["15094806"]["commercial_ok"])
            self.assertEqual(
                by_id["15002034"]["external_link_url"],
                "http://ncpms.rda.go.kr/npms/OpenApiInfo.np",
            )


if __name__ == "__main__":
    unittest.main()
