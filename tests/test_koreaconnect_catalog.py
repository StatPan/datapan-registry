"""Offline unit tests for Step 1B koreaconnect multi-provider catalog collector & cross-mapper."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
COLLECTOR_PATH = ROOT / "scripts" / "collect-koreaconnect-catalog.py"
INDEX_BUILDER_PATH = ROOT / "scripts" / "build-public-catalog-index.py"


def _load_module(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


collector = _load_module(COLLECTOR_PATH, "collect_koreaconnect_catalog")
index_builder = _load_module(INDEX_BUILDER_PATH, "build_public_catalog_index")


class TestKoreaconnectCatalog(unittest.TestCase):
    def setUp(self) -> None:
        self.registry_specs = [
            {
                "id": "15084084",
                "provider": "data.go.kr",
                "title": "기상청_단기예보 조회서비스",
                "organization": "기상청",
                "source": {"raw": {"api_type": "REST", "request_cnt": 70680, "is_confirmed_for_dev_nm": "자동승인"}},
                "operations": [
                    {
                        "name": "단기예보조회",
                        "url": "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst",
                    }
                ],
            },
            {
                "id": "15081808",
                "provider": "data.go.kr",
                "title": "국세청_사업자등록정보 진위확인",
                "organization": "국세청",
                "source": {"raw": {"api_type": "REST", "request_cnt": 32366, "is_confirmed_for_dev_nm": "자동승인"}},
                "operations": [
                    {
                        "name": "상태조회",
                        "url": "https://api.odcloud.kr/api/nts-businessman/v1/status",
                    }
                ],
            },
            # Two specs sharing an identical operation path to prove ambiguous paths are NEVER guessed
            {
                "id": "15000001",
                "provider": "data.go.kr",
                "title": "공유경로 API A",
                "operations": [{"name": "getList", "url": "https://apis.data.go.kr/shared/common/getList"}],
            },
            {
                "id": "15000002",
                "provider": "data.go.kr",
                "title": "공유경로 API B",
                "operations": [{"name": "getList", "url": "https://apis.data.go.kr/shared/common/getList"}],
            },
        ]

    def test_deterministic_cross_mapping_and_zero_name_similarity_inference(self) -> None:
        path_index = collector.build_registry_operation_path_index(self.registry_specs)
        items = [
            # 1) Matched via explicit data.go.kr URL
            {
                "drsId": "KC-1001",
                "drsNm": "단기예보 조회",
                "provdInsttNm": "공공데이터포털(API)",
                "srcUrl": "https://www.data.go.kr/data/15084084/openapi.do",
                "gwUrl": "https://api.koreaconnect.kr/01/1/ABC123/1360000/VilageFcstInfoService_2.0/getVilageFcst",
                "useAplyAutoAprvYn": "Y",
            },
            # 2) Matched via unique normalized operation path (no data.go.kr URL present)
            {
                "drsId": "KC-1002",
                "drsNm": "사업자 상태 조회",
                "provdInsttNm": "공공데이터포털(API)",
                "gwUrl": "https://api.koreaconnect.kr/01/1/XYZ999/api/nts-businessman/v1/status",
                "useAplyAutoAprvYn": "Y",
            },
            # 3) Ambiguous path shared by 15000001 & 15000002 -> MUST stay unmapped
            {
                "drsId": "KC-1003",
                "drsNm": "공유경로 API A",
                "provdInsttNm": "공공데이터포털(API)",
                "gwUrl": "https://api.koreaconnect.kr/01/1/DUP001/shared/common/getList",
                "useAplyAutoAprvYn": "Y",
            },
            # 4) Exact same title as 15084084 but NO URL & NO matching path -> MUST NOT match by name
            {
                "drsId": "KC-1004",
                "drsNm": "기상청_단기예보 조회서비스",
                "provdInsttNm": "공공데이터포털(API)",
                "useAplyAutoAprvYn": "Y",
            },
            # 5) External private API: BC Card (lic=05 -> commercial prohibited)
            {
                "drsId": "KC-BC-01",
                "drsNm": "서울시 카드매출 상권지수",
                "provdInsttNm": "비씨카드",
                "lic": "05",
                "licNm": "출처표시+상업적이용금지+변경금지",
                "useAplyAutoAprvYn": "Y",
            },
            # 6) External API: KRX Open API (unclassified lic -> fail-closed manual_review upstream, byo_local_only gateway)
            {
                "drsId": "KC-KRX-01",
                "drsNm": "유가증권 일별매매정보",
                "provdInsttNm": "KRX open API",
                "useAplyAutoAprvYn": "Y",
            },
            # 7) External API: SME Big Data Platform YouTube free unrestricted
            {
                "drsId": "KC-SME-YT",
                "drsNm": "유튜브 수집 데이터",
                "provdInsttNm": "중소기업 빅데이터 플랫폼",
                "lic": "00",
                "licNm": "이용허락범위 제한 없음",
                "useAplyAutoAprvYn": "Y",
            },
        ]

        extra_routes, external_catalog = collector.build_koreaconnect_outputs(
            items,
            registry_path_index=path_index,
            generated_at="2026-12-09T14:00:00Z",
        )

        # Only 15084084 (URL) and 15081808 (unique path) matched
        self.assertEqual(sorted(extra_routes.keys()), ["15081808", "15084084"])
        self.assertEqual(extra_routes["15084084"][0]["match_rule"], "data_go_kr_url")
        self.assertEqual(extra_routes["15081808"][0]["match_rule"], "unique_registry_operation_path")
        for spec_id in ("15081808", "15084084"):
            route = extra_routes[spec_id][0]
            self.assertEqual(route["provider"], "portal.koreaconnect.kr")
            self.assertEqual(route["access_mode"], "byo_gateway")
            self.assertEqual(route["header_name"], "api_user_key_id")
            self.assertEqual(route["zone_policy"], "zone_a_byo_only")
            self.assertEqual(route["tos_boundary"], collector.TOS_BOUNDARY_CODE)

        summary = external_catalog["summary"]
        self.assertEqual(summary["matched_by_data_go_kr_url"], 1)
        self.assertEqual(summary["matched_by_unique_operation_path"], 1)
        self.assertEqual(summary["ambiguous_path_unmapped"], 1)
        self.assertEqual(summary["data_go_kr_channel_unmapped"], 2)
        self.assertEqual(summary["external_catalog_count"], 5)

        by_id = {row["id"]: row for row in external_catalog["datasets"]}
        # Name-only item stayed unmapped & source-qualified
        self.assertIn("koreaconnect:KC-1004", by_id)
        self.assertTrue(by_id["koreaconnect:KC-1004"]["is_data_go_kr_channel_unmapped"])

        # BC Card strictly byo_local_only on BOTH gateway and upstream license
        bc = by_id["koreaconnect:KC-BC-01"]
        self.assertEqual(bc["gateway_distribution_policy"], "byo_local_only")
        self.assertEqual(bc["available_zones"], ["zone_a_byo"])
        self.assertEqual(bc["observed_license"]["commercial_ok"], False)
        self.assertEqual(bc["observed_license"]["upstream_license_policy"], "byo_local_only")

        # SME YouTube unrestricted upstream, STILL byo_local_only through koreaconnect gateway ToS
        yt = by_id["koreaconnect:KC-SME-YT"]
        self.assertEqual(yt["gateway_distribution_policy"], "byo_local_only")
        self.assertEqual(yt["available_zones"], ["zone_a_byo"])
        self.assertEqual(yt["observed_license"]["commercial_ok"], True)
        self.assertEqual(yt["observed_license"]["upstream_license_policy"], "direct_upstream_review_eligible")

    def test_integration_with_build_public_catalog_index_extra_routes(self) -> None:
        path_index = collector.build_registry_operation_path_index(self.registry_specs)
        extra_routes, _ = collector.build_koreaconnect_outputs(
            [
                {
                    "drsId": "KC-2001",
                    "drsNm": "국세청 상태조회",
                    "srcUrl": "https://www.data.go.kr/data/15081808/openapi.do",
                    "useAplyAutoAprvYn": "Y",
                }
            ],
            registry_path_index=path_index,
            generated_at="2026-12-09T14:00:00Z",
        )
        source_rights = {
            "generated_at": "2026-12-09T12:00:00Z",
            "entries": [
                {
                    "spec_id": "15081808",
                    "fetch_status": "ok",
                    "license_code": "unrestricted",
                    "license_raw": "이용허락범위 제한 없음",
                    "commercial_ok": True,
                    "derivative_ok": True,
                    "third_party_rights": False,
                    "is_free": True,
                }
            ],
        }
        index_doc = index_builder.build_public_catalog_index(
            self.registry_specs[:2],
            source_rights,
            extra_routes_by_spec_id=extra_routes,
            generated_at="2026-12-09T14:00:00Z",
        )
        ds_by_id = {d["id"]: d for d in index_doc["datasets"]}
        routes = ds_by_id["15081808"]["routes"]
        self.assertEqual([r["provider"] for r in routes], ["data.go.kr", "portal.koreaconnect.kr"])
        self.assertEqual(routes[1]["zone_policy"], "zone_a_byo_only")
        self.assertEqual(ds_by_id["15081808"]["distribution_policy"], "hosted_pack_ok")

    def test_cli_fail_closed_preserves_last_good_on_error_rate_breach(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            bad_input = tmp / "bad.json"
            bad_input.write_text(json.dumps({"error_rate": 0.25, "items": []}), encoding="utf-8")

            prev_routes = tmp / "prev_routes.json"
            prev_ext = tmp / "prev_ext.json"
            prev_routes.write_text('{"15081808":[{"provider":"portal.koreaconnect.kr"}]}\n', encoding="utf-8")
            prev_ext.write_text('{"schema_version":"datapan.koreaconnect-external-catalog.v1","datasets":[]}\n', encoding="utf-8")

            out_routes = tmp / "out_routes.json"
            out_ext = tmp / "out_ext.json"

            proc = subprocess.run(
                [
                    sys.executable,
                    str(COLLECTOR_PATH),
                    "--input",
                    str(bad_input),
                    "--output-extra-routes",
                    str(out_routes),
                    "--output-external-catalog",
                    str(out_ext),
                    "--previous-extra-routes",
                    str(prev_routes),
                    "--previous-external-catalog",
                    str(prev_ext),
                    "--max-error-rate",
                    "0.05",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "aborted_error_rate_threshold")
            self.assertTrue(payload["last_good_preserved"])
            self.assertEqual(out_routes.read_text(encoding="utf-8"), prev_routes.read_text(encoding="utf-8"))
            self.assertEqual(out_ext.read_text(encoding="utf-8"), prev_ext.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
