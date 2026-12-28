"""Offline unit tests for Step 1B koreaconnect multi-provider catalog collector & cross-mapper."""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

from tests.rights_fixture import manifest_path, snapshot
import urllib.error
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
COLLECTOR_PATH = ROOT / "scripts" / "collect-koreaconnect-catalog.py"
INDEX_BUILDER_PATH = ROOT / "scripts" / "build-public-catalog-index.py"
FIXTURES = ROOT / "tests" / "fixtures" / "koreaconnect"
OBSERVED_AT = "2026-12-11T09:00:00Z"
LIST_PAYLOAD = (FIXTURES / "list.json").read_text(encoding="utf-8")
CAPTURED_IDS = {row["drsPvsnInstNm"]: row["drsno"] for row in json.loads(LIST_PAYLOAD)["apiLst"]}
OPENWEATHER_ID = CAPTURED_IDS["OpenWeather"]
BC_CARD_ID = CAPTURED_IDS["비씨카드"]


def _load_module(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


collector = _load_module(COLLECTOR_PATH, "collect_koreaconnect_catalog")
index_builder = _load_module(INDEX_BUILDER_PATH, "build_public_catalog_index")


def _detail_evidence(resource_id: str, code: str, text: str) -> dict[str, str]:
    return {
        "raw_code": code,
        "raw_text": text,
        "detail_url": collector._detail_url(resource_id),
        "observed_at": OBSERVED_AT,
    }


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
                "drsno": "KC-BC-01",
                "drsNm": "서울시 카드매출 상권지수",
                "provdInsttNm": "비씨카드",
                "detail_license": _detail_evidence("KC-BC-01", "05", "출처표시+상업적이용금지+변경금지"),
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
                "drsno": "KC-SME-YT",
                "drsNm": "유튜브 수집 데이터",
                "provdInsttNm": "중소기업 빅데이터 플랫폼",
                "detail_license": _detail_evidence("KC-SME-YT", "01", "제한없음"),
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

    def test_live_list_and_detail_shapes_are_parsed_and_retained(self) -> None:
        # Minimal extracts captured on 2026-12-11: getDigitalList, getMkApiDetail,
        # and the detail view's own getApiCall (030) for each of the two resources.
        detail_names = {OPENWEATHER_ID: "openweather", BC_CARD_ID: "bc-card"}
        detail_base = "https://portal.koreaconnect.kr/market/mk/getMkApiDetail?drsTcd=02&drsno="

        def public_response(request, timeout):
            if request.full_url == "https://portal.koreaconnect.kr/market/mk/getDigitalList":
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(request.get_header("X-requested-with"), "XMLHttpRequest")
                list_query = json.loads(request.data.decode().split("\r\n")[3])
                self.assertEqual((list_query["pageNo"], list_query["pageSz"], list_query["drsTcd"]), (1, 2, "02"))
                return LIST_PAYLOAD
            if request.full_url == "https://portal.koreaconnect.kr/market/cm/getApiCall":
                body = json.loads(request.data)
                resource_id = body["data"]["drsno"]
                self.assertEqual(body, {"id": "030", "data": {"drsTcd": "02", "drsno": resource_id}})
                self.assertEqual(request.get_header("Referer"), detail_base + resource_id)
                extension = "json"
            else:
                resource_id = request.full_url.removeprefix(detail_base)
                self.assertEqual(request.full_url, detail_base + resource_id)
                self.assertEqual(request.get_method(), "GET")
                extension = "html"
            return (FIXTURES / f"{detail_names[resource_id]}.{extension}").read_text(encoding="utf-8")

        with (
            patch.object(collector, "_read_public_response", side_effect=public_response) as http,
            patch.object(collector, "_utc_now_iso", return_value=OBSERVED_AT),
            patch.object(collector, "MIN_REQUEST_INTERVAL_SEC", 0),
        ):
            items, meta = collector.fetch_live_koreaconnect_catalog(page_size=2, max_pages=1)
        self.assertEqual(http.call_count, 5)
        self.assertEqual(meta["fetched_count"], 2)
        self.assertEqual(meta["total_reported"], json.loads(LIST_PAYLOAD)["rsltNocs"]["02"])
        self.assertEqual([item["drsno"] for item in items], [OPENWEATHER_ID, BC_CARD_ID])

        # Force only the weather item down the matched-route path with an explicit test link.
        items[0]["srcUrl"] = "https://www.data.go.kr/data/15084084/openapi.do"
        routes, catalog = collector.build_koreaconnect_outputs(items)
        weather = routes["15084084"][0]
        bc_card = catalog["datasets"][0]
        self.assertEqual(bc_card["id"], f"koreaconnect:{BC_CARD_ID}")
        self.assertEqual(bc_card["organization"], "비씨카드")
        for row, resource_id, code, text in (
            (weather, OPENWEATHER_ID, "02", "출처표시"),
            (bc_card, BC_CARD_ID, "05", "출처표시+상업적이용금지+변경금지"),
        ):
            with self.subTest(resource_id=resource_id):
                evidence = row["observed_license"]
                self.assertEqual(evidence["raw_code"], code)
                self.assertEqual(evidence["raw_text"], text)
                self.assertEqual(evidence["detail_url"], detail_base + resource_id)
                self.assertEqual(evidence["observed_at"], OBSERVED_AT)
                self.assertEqual(row["portal_url"], evidence["detail_url"])
                self.assertEqual(row["zone_policy"], "zone_a_byo_only")
                self.assertEqual(row["gateway_distribution_policy"], "byo_local_only")
                self.assertEqual(row["available_zones"], ["zone_a_byo"])
        self.assertIs(weather["observed_license"]["commercial_ok"], True)
        self.assertIs(bc_card["observed_license"]["commercial_ok"], False)

    def test_license_codes_01_through_05(self) -> None:
        for code, text, license_id, commercial, derivative, policy in (
            ("01", "제한없음", "unrestricted", True, True, "direct_upstream_review_eligible"),
            ("02", "출처표시", "kogl_1", True, True, "direct_upstream_review_eligible"),
            ("03", "출처표시 + 상업적 이용금지", "kogl_2", False, True, "byo_local_only"),
            ("04", "출처표시 + 변경금지", "kogl_3", True, False, "hosted_verbatim_only"),
            ("05", "출처표시+상업적이용금지+변경금지", "kogl_4", False, False, "byo_local_only"),
        ):
            with self.subTest(code=code):
                self.assertEqual(collector.classify_koreaconnect_license(code, text), {
                    "license_code": license_id,
                    "commercial_ok": commercial,
                    "derivative_ok": derivative,
                    "upstream_license_policy": policy,
                })

    def test_missing_conflicting_or_unknown_detail_terms_require_review(self) -> None:
        for code, text in (
            ("02", None), (None, "출처표시"), ("03", "출처표시"),
            ("02", "출처표시+상업적이용금지"), ("05", "출처표시"), ("99", "출처표시"),
        ):
            with self.subTest(code=code, text=text):
                license_info = collector.classify_koreaconnect_license(code, text)
                self.assertEqual(license_info["upstream_license_policy"], "manual_review")
                self.assertIsNone(license_info["commercial_ok"])
                self.assertIsNone(license_info["derivative_ok"])

    def test_list_license_fields_are_not_evidence(self) -> None:
        _, catalog = collector.build_koreaconnect_outputs([
            {"drsno": OPENWEATHER_ID, "lic": "02", "licNm": "출처표시"},
        ])
        evidence = catalog["datasets"][0]["observed_license"]
        self.assertEqual(evidence["upstream_license_policy"], "manual_review")
        self.assertIsNone(evidence["observed_at"])

    def test_failed_detail_requests_and_wrong_resource_code_do_not_grant_rights(self) -> None:
        weather_html = (FIXTURES / "openweather.html").read_text(encoding="utf-8")
        weather_metadata = (FIXTURES / "openweather.json").read_text(encoding="utf-8")
        for responses, expected_code, expected_text, failed in (
            ([TimeoutError(), weather_metadata], "02", None, True),
            ([weather_html, TimeoutError()], None, "출처표시", True),
            ([weather_html, weather_metadata.replace(OPENWEATHER_ID, BC_CARD_ID)], None, "출처표시", True),
            ([weather_html + weather_html, weather_metadata], "02", None, False),
            ([weather_html.replace(OPENWEATHER_ID, BC_CARD_ID), weather_metadata], "02", None, True),
            ([f'<script>\nDATA.drsno = "{OPENWEATHER_ID}";\n</script>',
              weather_metadata.replace('"02"', 'null')], None, None, False),
        ):
            with self.subTest(code=expected_code, text=expected_text):
                transport = Mock(read=Mock(side_effect=responses))
                detail, fetch_failed = collector.fetch_detail_license(OPENWEATHER_ID, transport)
                self.assertIs(fetch_failed, failed)
                self.assertEqual(detail["raw_code"], expected_code)
                self.assertEqual(detail["raw_text"], expected_text)
                _, catalog = collector.build_koreaconnect_outputs([
                    {"drsno": OPENWEATHER_ID, "detail_license": detail},
                ])
                self.assertIsNone(catalog["datasets"][0]["observed_license"]["commercial_ok"])

    def test_fallback_id_collision_never_fetches_or_reuses_other_resource_rights(self) -> None:
        for fallback_key in ("id", "opId", "seq", "drsId"):
            with self.subTest(fallback_key=fallback_key):
                rows = [
                    {fallback_key: OPENWEATHER_ID, "title": "Fallback row",
                     "detail_license": _detail_evidence(OPENWEATHER_ID, "02", "출처표시")},
                    {"drsno": OPENWEATHER_ID, "title": "Real resource"},
                ]
                with (
                    patch.object(collector, "_read_public_response", return_value=json.dumps({"apiLst": rows, "total": 2})),
                    patch.object(collector, "fetch_detail_license", return_value=(
                        _detail_evidence(OPENWEATHER_ID, "02", "출처표시"), False,
                    )) as fetch_detail,
                ):
                    items, fetch = collector.fetch_live_koreaconnect_catalog()
                fetch_detail.assert_called_once()
                self.assertEqual(fetch_detail.call_args.args[0], OPENWEATHER_ID)
                self.assertIsNone(fetch["abort_reason"])
                for built_from in (items, rows):  # live and offline replay entry points
                    _, catalog = collector.build_koreaconnect_outputs(built_from)
                    by_title = {row["title"]: row for row in catalog["datasets"]}
                    fallback = by_title["Fallback row"]["observed_license"]
                    self.assertIsNone(fallback["detail_url"])
                    self.assertEqual(fallback["upstream_license_policy"], "manual_review")
                    self.assertIsNone(fallback["commercial_ok"])
                    self.assertIsNone(fallback["derivative_ok"])
                    self.assertIs(by_title["Real resource"]["observed_license"]["commercial_ok"],
                                  True if built_from is items else None)

    def _assert_abort_preserves_outputs(self, expected_status, response, *live_args):
        with tempfile.TemporaryDirectory() as tmpdir:
            routes = pathlib.Path(tmpdir) / "routes.json"
            catalog = pathlib.Path(tmpdir) / "catalog.json"
            routes.write_bytes(b'{"previous":[]}\r\n')
            catalog.write_bytes(b'{"datasets":[]}\r\n')
            stdout = io.StringIO()
            with (
                patch.object(collector, "_read_public_response", side_effect=response),
                patch.object(collector.time, "sleep"),
                redirect_stdout(stdout),
            ):
                result = collector.main([
                    "--live", "--output-extra-routes", str(routes), "--output-external-catalog", str(catalog), *live_args,
                ])
            self.assertEqual(result, 2)
            report = json.loads(stdout.getvalue())
            self.assertEqual(report["status"], expected_status)
            self.assertTrue(report["last_good_preserved"])
            self.assertEqual(routes.read_bytes(), b'{"previous":[]}\r\n')
            self.assertEqual(catalog.read_bytes(), b'{"datasets":[]}\r\n')
            return report["fetch_metadata"]

    def test_unrecovered_list_page_gap_aborts_at_exactly_five_percent(self) -> None:
        requested_pages = []

        def read(request, timeout):
            self.assertEqual(request.full_url, collector.PORTAL_LIST_ENDPOINT)
            page = json.loads(request.data.decode().split("\r\n")[3])["pageNo"]
            requested_pages.append(page)
            if page == 20:
                raise urllib.error.HTTPError(request.full_url, 429, "throttled", {"Retry-After": "1"}, None)
            return json.dumps({"apiLst": [{"drsno": str(page)}], "total": 20, "paging": {"pageNo": page}})

        meta = self._assert_abort_preserves_outputs("aborted_list_page_gap", read, "--page-size", "1")
        self.assertEqual(requested_pages, list(range(1, 20)) + [20, 20, 20])
        self.assertEqual(meta["error_rate"], 0.05)
        self.assertEqual(meta["fetched_count"], 19)
        self.assertEqual(meta["detail_attempted"], 0)

    def test_incomplete_successful_list_page_aborts(self) -> None:
        response = json.dumps({"apiLst": [], "total": 2, "paging": {"pageNo": 1}})
        meta = self._assert_abort_preserves_outputs("aborted_list_page_gap", [response])
        self.assertEqual(meta["pages_failed"], 1)

    def test_detail_outage_aborts_even_with_a_complete_list(self) -> None:
        def read(request, timeout):
            if request.full_url == collector.PORTAL_LIST_ENDPOINT:
                return json.dumps({"apiLst": [{"drsno": str(i)} for i in range(5)], "total": 5})
            raise TimeoutError()

        meta = self._assert_abort_preserves_outputs("aborted_detail_outage", read)
        self.assertEqual(meta["pages_failed"], 0)
        self.assertEqual(meta["detail_eligible"], 5)
        self.assertEqual((meta["detail_attempted"], meta["detail_failed"]), (2, 2))

    def test_genuinely_missing_detail_terms_do_not_count_as_outage(self) -> None:
        responses = [
            json.dumps({"apiLst": [{"drsno": "resource"}], "total": 1}),
            '<script>\nDATA.drsno = "resource";\n</script>',
            json.dumps({"rslt": "SUCCESS", "data": {"drsBas": {"drsno": "resource"}}}),
        ]
        with (
            patch.object(collector, "_read_public_response", side_effect=responses),
            patch.object(collector, "MIN_REQUEST_INTERVAL_SEC", 0),
        ):
            items, meta = collector.fetch_live_koreaconnect_catalog()
        self.assertIsNone(meta["abort_reason"])
        self.assertEqual(meta["detail_failed"], 0)
        self.assertEqual(collector.build_koreaconnect_outputs(items)[1]["datasets"][0]
                         ["observed_license"]["upstream_license_policy"], "manual_review")

    def test_transport_honors_retry_after_and_paces_requests(self) -> None:
        now = 0.0
        starts = []
        request = collector.urllib.request.Request(collector.PORTAL_LIST_ENDPOINT)

        def sleep(seconds):
            nonlocal now
            now += seconds

        def read(req, timeout):
            starts.append((now, timeout))
            if len(starts) == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "throttled", {"Retry-After": "5"}, None)
            if len(starts) == 2:
                raise TimeoutError()
            return "ok"

        with (
            patch.object(collector.time, "monotonic", side_effect=lambda: now),
            patch.object(collector.time, "sleep", side_effect=sleep),
            patch.object(collector, "_read_public_response", side_effect=read),
        ):
            transport = collector._PortalTransport(timeout_sec=20, run_deadline_sec=8)
            self.assertEqual(transport.read(request), "ok")
            self.assertEqual(transport.read(request), "ok")
        self.assertEqual(starts, [(0, 8), (5, 3), (7, 1), (7.25, 0.75)])

    @unittest.skipUnless(hasattr(collector.signal, "setitimer"), "requires POSIX timers")
    def test_http_attempt_has_wall_clock_timeout(self) -> None:
        opener = Mock()
        opener.open.side_effect = lambda *args, **kwargs: collector.time.sleep(2)
        request = collector.urllib.request.Request(collector.PORTAL_LIST_ENDPOINT)
        with patch.object(collector.urllib.request, "build_opener", return_value=opener):
            with self.assertRaisesRegex(TimeoutError, "wall-clock budget"):
                collector._read_public_response(request, 0.05)

    def test_retry_after_beyond_deadline_aborts_without_retry(self) -> None:
        def read(request, timeout):
            self.assertEqual(request.full_url, collector.PORTAL_LIST_ENDPOINT)
            self.assertLessEqual(timeout, 2)
            raise urllib.error.HTTPError(request.full_url, 429, "throttled", {"Retry-After": "60"}, None)

        meta = self._assert_abort_preserves_outputs("aborted_run_deadline", read, "--run-deadline-sec", "2")
        self.assertEqual(meta["pages_attempted"], 1)
        self.assertEqual(meta["fetched_count"], 0)

    def test_integration_with_build_public_catalog_index_extra_routes(self) -> None:
        path_index = collector.build_registry_operation_path_index(self.registry_specs)
        extra_routes, _ = collector.build_koreaconnect_outputs(
            [
                {
                    "drsno": "KC-2001",
                    "detail_license": _detail_evidence("KC-2001", "02", "출처표시"),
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
            snapshot(source_rights["entries"]),
            operation_manifest_path=manifest_path(self, self.registry_specs[:2]),
            extra_routes_by_spec_id=extra_routes,
            generated_at="2026-12-09T14:00:00Z",
        )
        ds_by_id = {d["id"]: d for d in index_doc["datasets"]}
        routes = ds_by_id["15081808"]["routes"]
        self.assertEqual([r["provider"] for r in routes], ["data.go.kr", "portal.koreaconnect.kr"])
        self.assertIs(routes[1]["observed_license"]["commercial_ok"], True)
        self.assertEqual(routes[1]["zone_policy"], "zone_a_byo_only")
        self.assertEqual(routes[1]["gateway_distribution_policy"], "byo_local_only")
        self.assertEqual(routes[1]["available_zones"], ["zone_a_byo"])
        # Only independent data.go.kr rights qualify the dataset; the extra route cannot grant that policy.
        self.assertEqual(ds_by_id["15081808"]["distribution_policy"], "hosted_pack_ok")
        no_rights_index = index_builder.build_public_catalog_index(
            self.registry_specs[1:2], snapshot([]), extra_routes_by_spec_id=extra_routes,
            operation_manifest_path=manifest_path(self, self.registry_specs[1:2]),
        )
        self.assertEqual(no_rights_index["datasets"][0]["distribution_policy"], "manual_review")
        self.assertEqual(no_rights_index["summary"]["zone_b_hosted_eligible"], 0)
        self.assertEqual(no_rights_index["datasets"][0]["available_zones"], ["zone_a_byo"])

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
