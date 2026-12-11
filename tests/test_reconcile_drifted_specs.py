#!/usr/bin/env python3
"""Unit tests for scripts/reconcile-drifted-specs.py."""

from __future__ import annotations

import importlib.util
import pathlib
import unittest

SCRIPT_PATH = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "reconcile-drifted-specs.py"
SPEC = importlib.util.spec_from_file_location("reconcile_drifted_specs", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class ReconcileDriftedSpecsTests(unittest.TestCase):
    def test_normalize_operation_leaf_strips_version_suffixes(self) -> None:
        self.assertEqual(
            MOD.normalize_operation_leaf("http://apis.data.go.kr/1160100/service/GetStockSecuritiesInfoService/getStockPriceInfo"),
            MOD.normalize_operation_leaf("https://apis.data.go.kr/1160100/GetStockSecuritiesInfoService_V2/getStockPriceInfo_V2"),
        )
        self.assertEqual(
            MOD.normalize_operation_leaf("http://apis.data.go.kr/1613000/AptBasisInfoServiceV4/getAphusBassInfoV4"),
            MOD.normalize_operation_leaf("https://apis.data.go.kr/1613000/AptBasisInfoServiceV5/getAphusBassInfoV5"),
        )
        self.assertEqual(
            MOD.normalize_operation_leaf("https://apis.data.go.kr/1471000/CsmtcsMfcrtrInfoService02/getCsmtcsMfcrtrInfoList01"),
            MOD.normalize_operation_leaf("https://apis.data.go.kr/1471000/CsmtcsMfcrtrInfoService02/getCsmtcsMfcrtrInfoList02"),
        )

    def test_reconcile_active_swagger_with_v2_to_v3_gateway_fallback(self) -> None:
        html = (
            '<html><script>var spec = {"swagger":"2.0","host":"apis.data.go.kr/1613000/AptIndvdlzManageCostServiceV3",'
            '"basePath":"","schemes":["https","http"],'
            '"paths":{"/getHsmpHeatCostInfoV2":{"get":{"summary":"난방비"}},'
            '"/getHsmpWaterPurifierTankFeeInfoV3":{"get":{"summary":"정화조"}}}};</script></html>'
        )
        row = {
            "id": "15059469",
            "title": "국토교통부_공동주택관리비(개별사용료)정보제공서비스",
            "source": {"raw": {"end_point_url": "http://apis.data.go.kr/1613000/AptIndvdlzManageCostServiceV2"}},
            "operations": [
                {
                    "name": "난방비",
                    "endpoint": "http://apis.data.go.kr/1613000/AptIndvdlzManageCostServiceV2/getHsmpHeatCostInfoV2",
                    "source": {"raw": {"operation_url": "http://apis.data.go.kr/1613000/AptIndvdlzManageCostServiceV2/getHsmpHeatCostInfoV2"}},
                },
                {
                    "name": "정화조",
                    "endpoint": "http://apis.data.go.kr/1613000/AptIndvdlzManageCostServiceV2/getHsmpWaterPurifierTankFeeInfoV2",
                    "source": {"raw": {"operation_url": "http://apis.data.go.kr/1613000/AptIndvdlzManageCostServiceV2/getHsmpWaterPurifierTankFeeInfoV2"}},
                },
            ],
        }

        def fake_fetch(url: str) -> tuple[int, str]:
            if url.endswith("/openapi.json"):
                return 200, '{"@type":"Dataset","name":"ok"}'
            return 200, html

        def fake_probe(url: str) -> tuple[int, str]:
            if url.endswith("V2"):
                return 400, "<errMsg>NO_OPENAPI_SERVICE_ERROR</errMsg>"
            return 401, "Unauthorized"

        rec = MOD.reconcile_dataset_row(row, fetch_fn=fake_fetch, probe_fn=fake_probe, verify_live=True)
        self.assertEqual(rec["action"], "updated_endpoints")
        self.assertEqual(rec["operations_updated"], 2)
        self.assertEqual(rec["fallback_v_adjustments"], 1)
        self.assertEqual(
            row["operations"][0]["endpoint"],
            "https://apis.data.go.kr/1613000/AptIndvdlzManageCostServiceV3/getHsmpHeatCostInfoV3",
        )
        self.assertEqual(
            row["operations"][1]["source"]["raw"]["operation_url"],
            "https://apis.data.go.kr/1613000/AptIndvdlzManageCostServiceV3/getHsmpWaterPurifierTankFeeInfoV3",
        )

    def test_reconcile_marks_confirmed_upstream_deletion(self) -> None:
        row = {
            "id": "3043385",
            "title": "한국소비자원_생필품 가격 정보",
            "source": {"raw": {"is_deleted": "N", "is_list_deleted": "N"}},
            "operations": [{"name": "조회", "source": {"raw": {"is_deleted": "N", "is_list_deleted": "N"}}}],
        }

        def fake_fetch(url: str) -> tuple[int, str]:
            return 200, '{"@type":"Dataset","description":"해당 데이터는 존재하지 않습니다."}'

        rec = MOD.reconcile_dataset_row(row, fetch_fn=fake_fetch, probe_fn=lambda _: (404, ""), verify_live=True)
        self.assertEqual(rec["action"], "marked_deleted_upstream")
        self.assertEqual(row["source"]["raw"]["is_deleted"], "Y")
        self.assertEqual(row["source"]["raw"]["is_list_deleted"], "Y")
        self.assertEqual(row["operations"][0]["source"]["raw"]["is_deleted"], "Y")

    def test_reconcile_epost_wadl_replacement(self) -> None:
        html = (
            '<div>http://openapi.epost.go.kr/postal/retrieveNewAdressAreaCdService/'
            'retrieveNewAdressAreaCdService/getNewAddressListAreaCd</div>'
            '<div>http://openapi.epost.go.kr:80/postal/retrieveNewAdressAreaCdService?_wadl&type=xml</div>'
        )
        row = {
            "id": "15000124",
            "title": "도로명주소조회서비스",
            "source": {"raw": {"end_point_url": "http://openapi.epost.go.kr:80/postal/retrieveNewAdressAreaCdService?_wadl&type=xml"}},
            "operations": [
                {
                    "name": "조회",
                    "endpoint": "http://openapi.epost.go.kr:80/postal/retrieveNewAdressAreaCdService?_wadl&type=xml",
                    "source": {"raw": {"operation_url": ""}},
                }
            ],
        }

        def fake_fetch(url: str) -> tuple[int, str]:
            if url.endswith("/openapi.json"):
                return 200, '{"@type":"Dataset","name":"epost"}'
            return 200, html

        rec = MOD.reconcile_dataset_row(row, fetch_fn=fake_fetch, probe_fn=lambda _: (200, "<xml/>"), verify_live=True)
        self.assertEqual(rec["action"], "updated_endpoints")
        self.assertEqual(
            row["operations"][0]["endpoint"],
            "http://openapi.epost.go.kr/postal/retrieveNewAdressAreaCdService/retrieveNewAdressAreaCdService/getNewAddressListAreaCd",
        )

    def test_reconcile_fails_closed_when_all_probes_fail(self) -> None:
        html = '{"swagger":"2.0","host":"apis.data.go.kr/1160100/BrokenService","schemes":["https"],"paths":{"/op":{"get":{}}}}'
        row = {
            "id": "99999999",
            "title": "broken",
            "operations": [{"name": "op", "endpoint": "https://apis.data.go.kr/1160100/BrokenService/op"}],
        }
        with self.assertRaises(RuntimeError):
            MOD.reconcile_dataset_row(
                row,
                fetch_fn=lambda u: (200, "{}" if u.endswith(".json") else html),
                probe_fn=lambda _: (404, "Not Found"),
                verify_live=True,
            )


if __name__ == "__main__":
    unittest.main()
