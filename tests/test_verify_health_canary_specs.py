#!/usr/bin/env python3
"""Deterministic unit tests for scripts/verify-health-canary-specs.py."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import tempfile
import unittest
from unittest import mock
import urllib.error

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT / "scripts/verify-health-canary-specs.py"
SPEC = importlib.util.spec_from_file_location("verify_health_canary_specs", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def sample_catalog() -> dict:
    return {
        "schema_version": "datapan.health-probe-catalog.v1",
        "entries": [
            {
                "operation_id": "dpr-op-00000001",
                "aliases": {"dataset_id": "15000480", "operation_name": "명절 비상진료기관 조회"},
                "endpoint": {
                    "scheme": "https",
                    "host": "apis.data.go.kr",
                    "path": "/B552657/ErmctInfoInqireService/getEgytListInfoInqire",
                },
            },
            {
                "operation_id": "dpr-op-00000004",
                "aliases": {"dataset_id": "15001839", "operation_name": "민간 자원별 제공서비스 정보 조회"},
                "endpoint": {
                    "scheme": "http",
                    "host": "apis.data.go.kr",
                    "path": "/B554287/resrceInfoInqireService/getPrvateResrcByProvdServiceInfoInqire",
                },
            },
            {
                "operation_id": "dpr-op-00000007",
                "aliases": {"dataset_id": "15004206", "operation_name": "주변지역 기상정보 실시간 데이터 조회"},
                "endpoint": {
                    "scheme": "http",
                    "host": "www.korad.or.kr",
                    "path": "/openapi/service/weatherMoniterSvc/getWeatherMoniterDataList",
                },
            },
        ],
    }


class VerifyHealthCanarySpecsTest(unittest.TestCase):
    def test_detects_ok_v1_to_v2_drift_and_upstream_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            catalog_path = tmp_path / "catalog.json"
            fixture_dir = tmp_path / "fixtures"
            fixture_dir.mkdir()
            catalog_path.write_text(json.dumps(sample_catalog(), ensure_ascii=False), encoding="utf-8")

            # Healthy match (scheme http/https normalized, pinned path under live base)
            (fixture_dir / "15000480.json").write_text(
                json.dumps(
                    {
                        "name": "국립중앙의료원_전국 명절 비상 진료기관",
                        "dateModified": "2026-10-01",
                        "distribution": [
                            {"contentUrl": "http://apis.data.go.kr/B552657/ErmctInfoInqireService"}
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            # v1 -> v2 drift (15001839 real incident)
            (fixture_dir / "15001839.json").write_text(
                json.dumps(
                    {
                        "name": "한국사회보장정보원_자원정보서비스 현황",
                        "dateModified": "2026-09-01",
                        "distribution": [
                            {"contentUrl": "https://apis.data.go.kr/B554287/resrceInfoInqireService2"}
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            # Deleted upstream dataset (15004206 real incident)
            (fixture_dir / "15004206.json").write_text(
                json.dumps(
                    {
                        "@context": "https://schema.org",
                        "@type": "Dataset",
                        "description": "해당 데이터는 존재하지 않습니다.",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            report = MODULE.verify_catalog(catalog_path, fixture_dir=fixture_dir, observed_at="2026-12-10T02:30:00Z")
            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["counts"], {"total": 3, "ok": 1, "deleted_upstream": 1, "endpoint_drifted": 1, "fetch_error": 0})
            by_op = {r["operation_id"]: r for r in report["results"]}
            self.assertEqual(by_op["dpr-op-00000001"]["status"], "ok")
            self.assertEqual(by_op["dpr-op-00000004"]["status"], "endpoint_drifted")
            self.assertEqual(by_op["dpr-op-00000007"]["status"], "deleted_upstream")

            out_path = tmp_path / "out.json"
            self.assertEqual(
                MODULE.main(["--catalog", str(catalog_path), "--catalog-fixture-dir", str(fixture_dir), "--output", str(out_path)]),
                1,
            )
            self.assertEqual(
                MODULE.main(["--catalog", str(catalog_path), "--catalog-fixture-dir", str(fixture_dir), "--output", str(out_path), "--report-only"]),
                0,
            )

    def test_all_healthy_passes_with_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            catalog_path = tmp_path / "catalog.json"
            fixture_dir = tmp_path / "fixtures"
            fixture_dir.mkdir()
            cat = sample_catalog()
            cat["entries"] = [cat["entries"][0]]
            catalog_path.write_text(json.dumps(cat, ensure_ascii=False), encoding="utf-8")
            (fixture_dir / "15000480.json").write_text(
                json.dumps(
                    {
                        "name": "국립중앙의료원_전국 명절 비상 진료기관",
                        "distribution": [{"contentUrl": "https://apis.data.go.kr/B552657/ErmctInfoInqireService/"}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            out_path = tmp_path / "ok.json"
            rc = MODULE.main(["--catalog", str(catalog_path), "--catalog-fixture-dir", str(fixture_dir), "--output", str(out_path)])
            self.assertEqual(rc, 0)
            parsed = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["status"], "pass")

    def test_fetch_error_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            catalog_path = tmp_path / "catalog.json"
            fixture_dir = tmp_path / "fixtures"
            fixture_dir.mkdir()
            cat = sample_catalog()
            cat["entries"] = [cat["entries"][0]]
            catalog_path.write_text(json.dumps(cat, ensure_ascii=False), encoding="utf-8")
            (fixture_dir / "15000480.json").write_text(
                json.dumps({"_http_status": 503, "_error": "http_error_503"}),
                encoding="utf-8",
            )
            report = MODULE.verify_catalog(catalog_path, fixture_dir=fixture_dir)
            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["counts"]["fetch_error"], 1)


    def test_live_requests_are_serial_paced_and_stop_on_throttling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "catalog.json"
            path.write_text(json.dumps(sample_catalog()), encoding="utf-8")
            clock = [0.0]
            starts = []

            def sleep(delay):
                clock[0] += delay

            def fetch(dataset_id, timeout, fixture_dir):
                starts.append((clock[0], timeout))
                return 429, None, "http_error_429"

            with mock.patch.object(MODULE.time, "monotonic", side_effect=lambda: clock[0]), \
                 mock.patch.object(MODULE.time, "sleep", side_effect=sleep), \
                 mock.patch.object(MODULE, "fetch_catalog_json", side_effect=fetch):
                report = MODULE.verify_catalog(path, timeout=1000, workers=100)
            self.assertEqual(starts, [(0.0, 30.0), (1.0, 30.0)])
            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["counts"]["fetch_error"], 3)
            self.assertEqual(report["results"][2]["reason"], "not_attempted_throttling")

    def test_redirect_is_not_followed(self) -> None:
        handler = MODULE.NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "https://example.com"))
        error = urllib.error.HTTPError("https://www.data.go.kr/", 302, "Found", {}, None)
        opener = mock.Mock()
        opener.open.side_effect = error
        with mock.patch.object(MODULE.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(MODULE.fetch_catalog_json("123", 8), (302, None, "http_error_302"))
        self.assertEqual(opener.open.call_count, 1)

    def test_invalid_timeouts_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "catalog.json"
            path.write_text(json.dumps(sample_catalog()), encoding="utf-8")
            for timeout in (0, -1, float("nan"), float("inf")):
                with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                    MODULE.verify_catalog(path, timeout=timeout)

    def test_variable_request_preparation_is_paced_after_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "catalog.json"
            path.write_text(json.dumps(sample_catalog()), encoding="utf-8")
            clock = [0.0]
            starts = []
            preparations = iter((0.7, 0.0, 0.3))
            response = mock.MagicMock()
            response.status = 200
            response.read.return_value = b'{"name":"ok"}'
            response.__enter__.return_value = response
            opener = mock.Mock()
            def open_request(*args, **kwargs):
                starts.append(clock[0])
                clock[0] += 0.2
                return response
            opener.open.side_effect = open_request
            def build(*args):
                clock[0] += next(preparations)
                return opener
            def sleep(delay):
                clock[0] += delay
            with mock.patch.object(MODULE.time, "monotonic", side_effect=lambda: clock[0]), \
                 mock.patch.object(MODULE.time, "sleep", side_effect=sleep), \
                 mock.patch.object(MODULE.urllib.request, "build_opener", side_effect=build):
                report = MODULE.verify_catalog(path, workers=99)
            self.assertEqual(report["status"], "pass")
            self.assertGreaterEqual(starts[1] - starts[0], 1.0)
            self.assertGreaterEqual(starts[2] - starts[1], 1.0)

    def test_retry_after_stops_remaining_requests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "catalog.json"
            path.write_text(json.dumps(sample_catalog()), encoding="utf-8")
            error = urllib.error.HTTPError("https://www.data.go.kr/", 429, "throttled", {"Retry-After": "3600"}, None)
            opener = mock.Mock()
            opener.open.side_effect = error
            with mock.patch.object(MODULE.urllib.request, "build_opener", return_value=opener), \
                 mock.patch.object(MODULE.time, "sleep") as sleep:
                report = MODULE.verify_catalog(path)
            self.assertEqual(opener.open.call_count, 1)
            sleep.assert_not_called()
            self.assertEqual(report["counts"]["fetch_error"], 3)
            self.assertEqual(report["results"][1]["reason"], "not_attempted_throttling")

    def test_oversized_response_fails_closed(self) -> None:
        response = mock.MagicMock()
        response.status = 200
        response.read.return_value = b"x" * (MODULE.MAX_RESPONSE_BYTES + 1)
        response.__enter__.return_value = response
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch.object(MODULE.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(MODULE.fetch_catalog_json("123", 8), (200, None, "response_too_large"))
        response.read.assert_called_once_with(MODULE.MAX_RESPONSE_BYTES + 1)

    def _run_live(self, fetch_plan):
        """Run verify_catalog in live mode with a scripted fetch per dataset id.

        fetch_plan maps dataset_id -> list of fetch results consumed in order.
        """
        healthy = {
            "15000480": {"name": "ok", "distribution": [{"contentUrl": "https://apis.data.go.kr/B552657/ErmctInfoInqireService"}]},
            "15001839": {"name": "ok", "distribution": [{"contentUrl": "https://apis.data.go.kr/B554287/resrceInfoInqireService"}]},
            "15004206": {"name": "ok", "distribution": [{"contentUrl": "http://www.korad.or.kr/openapi/service/weatherMoniterSvc"}]},
        }
        calls = []
        sleeps = []
        clock = [0.0]

        def fetch(dataset_id, timeout, fixture_dir):
            calls.append(dataset_id)
            plan = fetch_plan.get(dataset_id)
            if plan:
                return plan.pop(0)
            return 200, healthy[dataset_id], None

        def sleep(delay):
            sleeps.append(delay)
            clock[0] += delay

        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "catalog.json"
            path.write_text(json.dumps(sample_catalog()), encoding="utf-8")
            with mock.patch.object(MODULE.time, "monotonic", side_effect=lambda: clock[0]), \
                 mock.patch.object(MODULE.time, "sleep", side_effect=sleep), \
                 mock.patch.object(MODULE, "fetch_catalog_json", side_effect=fetch):
                report = MODULE.verify_catalog(path)
        return report, calls, sleeps

    def test_transient_timeout_recovers_on_bounded_retry(self) -> None:
        report, calls, sleeps = self._run_live({"15001839": [(None, None, "network_error:TimeoutError")]})
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["counts"]["fetch_error"], 0)
        self.assertEqual(report["retry"]["passes_run"], 1)
        self.assertEqual(report["retry"]["recovered"], 1)
        by_op = {r["operation_id"]: r for r in report["results"]}
        self.assertEqual(by_op["dpr-op-00000004"]["attempts"], 2)
        self.assertEqual(by_op["dpr-op-00000001"]["attempts"], 1)
        self.assertEqual(calls.count("15001839"), 2)
        self.assertIn(MODULE.RETRY_COOLDOWN_SECONDS, sleeps)

    def test_persistent_timeout_still_fails_closed_after_max_passes(self) -> None:
        failures = [(None, None, "network_error:TimeoutError")] * (MODULE.MAX_RETRY_PASSES + 1)
        report, calls, _ = self._run_live({"15001839": list(failures)})
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["counts"]["fetch_error"], 1)
        self.assertEqual(report["retry"]["passes_run"], MODULE.MAX_RETRY_PASSES)
        self.assertEqual(report["retry"]["recovered"], 0)
        self.assertEqual(calls.count("15001839"), MODULE.MAX_RETRY_PASSES + 1)
        by_op = {r["operation_id"]: r for r in report["results"]}
        self.assertEqual(by_op["dpr-op-00000004"]["attempts"], MODULE.MAX_RETRY_PASSES + 1)

    def test_deletion_and_drift_are_never_retried(self) -> None:
        report, calls, sleeps = self._run_live({
            "15004206": [(404, None, None)],
            "15001839": [(200, {"name": "x", "distribution": [{"contentUrl": "https://apis.data.go.kr/B554287/other"}]}, None)],
        })
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["counts"]["deleted_upstream"], 1)
        self.assertEqual(report["counts"]["endpoint_drifted"], 1)
        self.assertEqual(report["retry"]["passes_run"], 0)
        self.assertEqual(len(calls), 3)
        self.assertNotIn(MODULE.RETRY_COOLDOWN_SECONDS, sleeps)

    def test_rate_limit_429_is_not_retried(self) -> None:
        report, calls, _ = self._run_live({"15001839": [(429, None, "http_error_429")]})
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["retry"]["passes_run"], 0)
        self.assertEqual(calls.count("15001839"), 1)

    def test_transient_5xx_without_retry_after_is_retried(self) -> None:
        report, calls, _ = self._run_live({"15000480": [(502, None, "http_error_502")]})
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["retry"]["recovered"], 1)
        self.assertEqual(calls.count("15000480"), 2)


if __name__ == "__main__":
    unittest.main()
