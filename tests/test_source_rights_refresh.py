"""Unit tests for Step 1A source-rights collector, diff sensor, and public catalog index builder."""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import shutil
import tempfile
import unittest
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_script(name: str) -> Any:
    path = ROOT / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.replace("-", "_").removesuffix(".py"), path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


COLLECTOR = _load_script("collect-data-go-kr-source-rights.py")
INDEX_BUILDER = _load_script("build-public-catalog-index.py")
GENERATOR = _load_script("generate-source-rights-catalog.py")


def _sample_registry_specs() -> list[dict[str, Any]]:
    return [
        {
            "id": "15000001",
            "provider": "data.go.kr",
            "title": "국토교통부_아파트 매매 실거래가 자료",
            "description": "아파트 매매 실거래가 신고 정보를 제공합니다.",
            "organization": "국토교통부",
            "source_category": "국토관리",
            "source_keywords": ["아파트", "실거래가", "매매"],
            "operations": [
                {"name": "아파트 매매 실거래가 조회"},
                {"name": "아파트 매매 상세 조회"},
            ],
            "source": {
                "url": "https://www.data.go.kr/catalog/15000001/openapi.json",
                "raw": {
                    "api_type": "REST",
                    "data_format": "XML",
                    "request_cnt": 50000,
                    "is_confirmed_for_dev_nm": "자동승인",
                    "updated_at": "2026-12-01",
                },
            },
        },
        {
            "id": "15000002",
            "provider": "data.go.kr",
            "title": "금융위원회_주식시세정보",
            "description": "국내 상장 주식 일별 시세를 제공합니다.",
            "organization": "금융위원회",
            "source_category": "재정금융",
            "source_keywords": ["주식", "시세", "KRX"],
            "operations": [{"name": "주식시세 조회"}],
            "source": {
                "url": "https://www.data.go.kr/catalog/15000002/openapi.json",
                "raw": {
                    "api_type": "REST",
                    "data_format": "JSON+XML",
                    "request_cnt": 42000,
                    "is_confirmed_for_dev_nm": "자동승인",
                    "updated_at": "2026-12-02",
                },
            },
        },
        {
            "id": "15000003",
            "provider": "data.go.kr",
            "title": "한국수출입은행_현재환율 API",
            "description": "외부 포털 LINK로 제공되는 환율 API입니다.",
            "organization": "한국수출입은행",
            "source_category": "재정금융",
            "source_keywords": ["환율"],
            "operations": [],
            "source": {
                "url": "https://www.data.go.kr/catalog/15000003/openapi.json",
                "raw": {
                    "api_type": "LINK",
                    "data_format": "JSON",
                    "request_cnt": 80000,
                    "is_confirmed_for_dev_nm": "심의승인",
                    "updated_at": "2026-11-20",
                },
            },
        },
        {
            "id": "15000004",
            "provider": "data.go.kr",
            "title": "삭제된 서비스 예시",
            "description": "원천에서 404 삭제된 서비스입니다.",
            "organization": "테스트기관",
            "source_category": "공공행정",
            "source_keywords": [],
            "operations": [],
            "source": {
                "url": "https://www.data.go.kr/catalog/15000004/openapi.json",
                "raw": {
                    "api_type": "REST",
                    "data_format": "JSON",
                    "request_cnt": 100,
                    "is_confirmed_for_dev_nm": "자동승인",
                },
            },
        },
    ]


class TestSourceRightsCollectorAndDiff(unittest.TestCase):
    def test_live_collection_handles_200_404_and_writes_validated_catalog(self) -> None:
        responses = {
            "https://www.data.go.kr/catalog/15000001/openapi.json": (
                200,
                json.dumps(
                    {
                        "license": {"name": "공공누리 1유형(출처표시)", "url": "https://www.kogl.or.kr/info/licenseType1.do"},
                        "isAccessibleForFree": True,
                        "dateModified": "2026-12-01",
                        "additionalProperty": [{"name": "업데이트 주기", "value": "월간"}],
                    },
                    ensure_ascii=False,
                ),
            ),
            "https://www.data.go.kr/catalog/15000002/openapi.json": (
                200,
                json.dumps(
                    {
                        "license": {"name": "공공누리 4유형(출처표시+상업적이용금지+변경금지)", "url": "https://www.kogl.or.kr/info/licenseType4.do"},
                        "isAccessibleForFree": True,
                        "dateModified": "2026-12-02",
                    },
                    ensure_ascii=False,
                ),
            ),
            "https://www.data.go.kr/catalog/15000003/openapi.json": (
                200,
                json.dumps(
                    {
                        "license": {"name": "이용허락범위 제한 없음"},
                        "isAccessibleForFree": True,
                        "dateModified": "2026-11-20",
                    },
                    ensure_ascii=False,
                ),
            ),
            "https://www.data.go.kr/catalog/15000004/openapi.json": (404, "Not Found"),
        }

        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            reg_path = tmp / "registry.json"
            reg_path.write_text(json.dumps(_sample_registry_specs(), ensure_ascii=False), encoding="utf-8")
            out_cat = tmp / "rights.json"
            out_diff = tmp / "diff.json"

            code, diff = COLLECTOR.run_collection_pipeline(
                registry_path=reg_path,
                observations_input=None,
                baseline_path=None,
                output_catalog=out_cat,
                output_diff=out_diff,
                schema_path=ROOT / "schemas" / "datapan.source-rights.v1.schema.json",
                validate=True,
                workers=2,
                retries=0,
                generated_at="2026-12-09T09:00:00Z",
                fetcher=lambda url: responses[url],
            )
            self.assertEqual(code, 0)
            self.assertEqual(diff["status"], "ok")
            self.assertEqual(diff["observation_stats"]["observed_entries"], 4)
            self.assertEqual(diff["observation_stats"]["fetch_error_count"], 0)
            catalog = json.loads(out_cat.read_text(encoding="utf-8"))
            by_id = {e["spec_id"]: e for e in catalog["entries"]}
            self.assertEqual(by_id["15000001"]["license_code"], "kogl_1")
            self.assertTrue(by_id["15000001"]["commercial_ok"])
            self.assertEqual(by_id["15000001"]["update_cycle"], "월간")
            self.assertEqual(by_id["15000002"]["license_code"], "kogl_4")
            self.assertFalse(by_id["15000002"]["commercial_ok"])
            self.assertEqual(by_id["15000004"]["fetch_status"], "not_found")

    def test_fail_closed_preserves_last_good_catalog_when_error_rate_exceeded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            reg_path = tmp / "registry.json"
            reg_path.write_text(json.dumps(_sample_registry_specs(), ensure_ascii=False), encoding="utf-8")
            out_cat = tmp / "rights.json"
            sentinel = '{"schema_version": "datapan.source-rights.v1", "sentinel": "last_good"}\n'
            out_cat.write_text(sentinel, encoding="utf-8")
            out_diff = tmp / "diff.json"

            code, diff = COLLECTOR.run_collection_pipeline(
                registry_path=reg_path,
                observations_input=None,
                baseline_path=None,
                output_catalog=out_cat,
                output_diff=out_diff,
                workers=1,
                retries=0,
                max_error_rate=0.05,
                generated_at="2026-12-09T09:00:00Z",
                fetcher=lambda url: (503, "Service Unavailable"),
            )
            self.assertEqual(code, 2)
            self.assertEqual(diff["status"], "failed_error_threshold")
            self.assertTrue(diff["last_good_preserved"])
            self.assertTrue(diff["requires_review"])
            self.assertEqual(out_cat.read_text(encoding="utf-8"), sentinel)

    def test_diff_sensor_detects_regressions_404_and_additions(self) -> None:
        baseline = GENERATOR.build_source_rights_catalog(
            [
                GENERATOR.normalize_observation_record(
                    {
                        "spec_id": "15000001",
                        "fetch_status": "ok",
                        "license_raw": "공공누리 제1유형(출처표시)",
                        "is_free": True,
                        "update_cycle": "일간",
                    },
                    default_observed_at="2026-12-01T00:00:00Z",
                ),
                GENERATOR.normalize_observation_record(
                    {
                        "spec_id": "15000002",
                        "fetch_status": "ok",
                        "license_raw": "이용허락범위 제한 없음",
                        "is_free": True,
                    },
                    default_observed_at="2026-12-01T00:00:00Z",
                ),
            ],
            generated_at="2026-12-01T00:00:00Z",
        )
        current = GENERATOR.build_source_rights_catalog(
            [
                GENERATOR.normalize_observation_record(
                    {
                        "spec_id": "15000001",
                        "fetch_status": "ok",
                        "license_raw": "공공누리 제4유형(출처표시+상업적이용금지+변경금지)",
                        "is_free": True,
                        "update_cycle": "월간",
                    },
                    default_observed_at="2026-12-09T00:00:00Z",
                ),
                GENERATOR.normalize_observation_record(
                    {
                        "spec_id": "15000002",
                        "fetch_status": "not_found",
                    },
                    default_observed_at="2026-12-09T00:00:00Z",
                ),
                GENERATOR.normalize_observation_record(
                    {
                        "spec_id": "15000099",
                        "fetch_status": "ok",
                        "license_raw": "공공누리 제1유형(출처표시)",
                        "is_free": True,
                    },
                    default_observed_at="2026-12-09T00:00:00Z",
                ),
            ],
            generated_at="2026-12-09T00:00:00Z",
        )

        diff = COLLECTOR.compute_source_rights_diff(
            baseline, current, generated_at="2026-12-09T09:00:00Z"
        )
        self.assertEqual(diff["status"], "ok")
        self.assertTrue(diff["requires_review"])
        self.assertEqual(diff["change_counts"]["added"], 1)
        self.assertEqual(diff["change_counts"]["removed_404"], 1)
        self.assertEqual(diff["change_counts"]["license_changed"], 1)
        self.assertEqual(diff["change_counts"]["commercial_eligibility_regressed"], 1)
        self.assertEqual(diff["change_counts"]["update_cycle_changed"], 1)
        self.assertEqual(
            diff["changes"]["commercial_eligibility_regressed"][0]["spec_id"],
            "15000001",
        )


class TestPublicCatalogIndexBuilder(unittest.TestCase):
    def test_distribution_policy_and_zone_separation_is_fail_closed(self) -> None:
        specs = _sample_registry_specs()
        rights_catalog = GENERATOR.build_source_rights_catalog(
            [
                GENERATOR.normalize_observation_record(
                    {
                        "spec_id": "15000001",
                        "fetch_status": "ok",
                        "license_raw": "공공누리 제1유형(출처표시)",
                        "is_free": True,
                        "update_cycle": "월간",
                    },
                    default_observed_at="2026-12-09T00:00:00Z",
                ),
                GENERATOR.normalize_observation_record(
                    {
                        "spec_id": "15000002",
                        "fetch_status": "ok",
                        "license_raw": "공공누리 제4유형(출처표시+상업적이용금지+변경금지)",
                        "is_free": True,
                    },
                    default_observed_at="2026-12-09T00:00:00Z",
                ),
                GENERATOR.normalize_observation_record(
                    {
                        "spec_id": "15000003",
                        "fetch_status": "ok",
                        "license_raw": "공공누리 제3유형(출처표시+변경금지)",
                        "is_free": True,
                        "external_link_url": "https://www.koreaexim.go.kr/ir/HPHKIR020M01",
                    },
                    default_observed_at="2026-12-09T00:00:00Z",
                ),
                GENERATOR.normalize_observation_record(
                    {
                        "spec_id": "15000004",
                        "fetch_status": "not_found",
                    },
                    default_observed_at="2026-12-09T00:00:00Z",
                ),
            ],
            generated_at="2026-12-09T00:00:00Z",
        )
        extra_routes = {
            "15000002": [
                {
                    "provider": "portal.koreaconnect.kr",
                    "access_mode": "byo_gateway",
                    "auth_model": "single_portal_key_per_operation_approval",
                    "portal_url": "https://portal.koreaconnect.kr/market/mk/getMkDigitStore",
                }
            ]
        }

        index_doc = INDEX_BUILDER.build_public_catalog_index(
            specs,
            rights_catalog,
            extra_routes_by_spec_id=extra_routes,
            generated_at="2026-12-09T09:00:00Z",
        )
        self.assertEqual(index_doc["schema_version"], "datapan.public-catalog-index.v1")
        # Ordered by (-request_count, id): 15000003 (80k), 15000001 (50k), 15000002 (42k), 15000004 (100)
        self.assertEqual(
            [row["id"] for row in index_doc["datasets"]],
            ["15000003", "15000001", "15000002", "15000004"],
        )

        by_id = {row["id"]: row for row in index_doc["datasets"]}
        self.assertEqual(by_id["15000001"]["distribution_policy"], "hosted_pack_ok")
        self.assertEqual(
            by_id["15000001"]["available_zones"],
            ["zone_a_byo", "zone_b_hosted_eligible"],
        )
        self.assertEqual(by_id["15000002"]["distribution_policy"], "byo_local_only")
        self.assertEqual(by_id["15000002"]["available_zones"], ["zone_a_byo"])
        self.assertEqual(len(by_id["15000002"]["routes"]), 2)
        self.assertEqual(by_id["15000002"]["routes"][1]["provider"], "portal.koreaconnect.kr")

        self.assertEqual(by_id["15000003"]["distribution_policy"], "hosted_verbatim_only")
        self.assertEqual(by_id["15000003"]["routes"][0]["access_mode"], "byo_external_link")
        self.assertEqual(
            by_id["15000003"]["routes"][0]["external_link_url"],
            "https://www.koreaexim.go.kr/ir/HPHKIR020M01",
        )
        self.assertEqual(by_id["15000004"]["distribution_policy"], "upstream_deleted")
        self.assertEqual(by_id["15000004"]["available_zones"], [])

        self.assertEqual(index_doc["summary"]["total_datasets"], 4)
        self.assertEqual(index_doc["summary"]["live_datasets"], 3)
        self.assertEqual(index_doc["summary"]["deleted_404"], 1)
        self.assertEqual(index_doc["summary"]["zone_b_hosted_eligible"], 2)
        self.assertEqual(index_doc["summary"]["byo_local_only"], 1)

    def test_third_party_rights_forces_byo_local_only(self) -> None:
        policy, zones = INDEX_BUILDER.derive_distribution_policy(
            {
                "fetch_status": "ok",
                "license_code": "kogl_1",
                "is_free": True,
                "commercial_ok": True,
                "derivative_ok": True,
                "third_party_rights": True,
            }
        )
        self.assertEqual(policy, "byo_local_only")
        self.assertEqual(zones, ["zone_a_byo"])

    def test_observe_single_spec_recovers_after_remote_disconnected_with_backoff(self) -> None:
        import http.client
        from unittest import mock

        attempts = {"count": 0}
        sleeps: list[float] = []

        def flaky_fetcher(url: str) -> tuple[int, str]:
            attempts["count"] += 1
            if attempts["count"] <= 2:
                raise http.client.RemoteDisconnected("Remote end closed connection without response")
            return (
                200,
                json.dumps(
                    {
                        "name": "테스트 API",
                        "license": "공공누리 제1유형",
                    }
                ),
            )

        with mock.patch.object(COLLECTOR.time, "sleep", side_effect=sleeps.append):
            entry, err = COLLECTOR.observe_single_spec(
                {
                    "spec_id": "15009999",
                    "source_url": "https://www.data.go.kr/catalog/15009999/openapi.json",
                },
                observed_at="2026-12-18T00:00:00Z",
                provider="data.go.kr",
                gen=GENERATOR,
                fetcher=flaky_fetcher,
                retries=4,
                retry_delay=0.8,
            )

        self.assertIsNone(err)
        assert entry is not None
        self.assertEqual(entry["fetch_status"], "ok")
        self.assertEqual(attempts["count"], 3)
        self.assertEqual(sleeps, [0.8, 1.6])

    def test_collector_defaults_bound_retry_timeout_and_error_guard(self) -> None:
        import inspect

        sig_obs = inspect.signature(COLLECTOR.observe_single_spec)
        self.assertEqual(sig_obs.parameters["retries"].default, 2)
        self.assertEqual(sig_obs.parameters["retry_delay"].default, 0.8)

        sig_fetch = inspect.signature(COLLECTOR.default_http_fetch)
        self.assertEqual(sig_fetch.parameters["timeout"].default, 10.0)

        sig_collect = inspect.signature(COLLECTOR.collect_observations)
        self.assertEqual(sig_collect.parameters["workers"].default, 6)
        self.assertEqual(sig_collect.parameters["retries"].default, 2)
        self.assertEqual(sig_collect.parameters["progress_interval"].default, 0)

        sig_pipeline = inspect.signature(COLLECTOR.run_collection_pipeline)
        self.assertEqual(sig_pipeline.parameters["retries"].default, 2)
        self.assertEqual(sig_pipeline.parameters["timeout"].default, 10.0)
        self.assertEqual(sig_pipeline.parameters["max_error_rate"].default, 0.05)

    def test_collect_observations_emits_periodic_progress_snapshots(self) -> None:
        stream = io.StringIO()
        targets = [
            {"spec_id": f"1500000{i}", "source_url": f"https://www.data.go.kr/catalog/1500000{i}/openapi.json"}
            for i in range(1, 4)
        ]

        def ok_fetcher(url: str) -> tuple[int, str]:
            return 200, json.dumps({"name": "테스트 API", "license": "공공누리 제1유형"})

        entries, errors = COLLECTOR.collect_observations(
            targets,
            observed_at="2026-12-26T00:00:00Z",
            provider="data.go.kr",
            gen=GENERATOR,
            fetcher=ok_fetcher,
            workers=2,
            retries=0,
            retry_delay=0.0,
            progress_interval=2,
            progress_stream=stream,
        )

        self.assertEqual(len(entries), 3)
        self.assertEqual(errors, [])
        progress = [
            json.loads(line)["source_rights_progress"]
            for line in stream.getvalue().splitlines()
        ]
        self.assertEqual([row["completed"] for row in progress], [2, 3])
        self.assertEqual(progress[-1]["total"], 3)
        self.assertEqual(progress[-1]["observed_entries"], 3)
        self.assertEqual(progress[-1]["fetch_errors"], 0)
        self.assertIn("elapsed_seconds", progress[-1])

    def test_source_rights_workflow_bounds_shards_and_requires_complete_set(self) -> None:
        workflow = (ROOT / ".github/workflows/source-rights-refresh.yml").read_text(encoding="utf-8")
        matrix_line = next(line for line in workflow.splitlines() if "shard: ${{" in line)
        self.assertIn(
            "'[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]'",
            matrix_line,
        )
        for fragment in (
            "timeout-minutes: 90",
            "max-parallel: 4",
            "SHARD_COUNT=16",
            "--timeout 10",
            "--retries 2",
            "--progress-interval 50",
            '--expected-shards "${SHARD_COUNT}"',
            "--write-partial-catalog",
            "--validate",
        ):
            self.assertIn(fragment, workflow)

    def test_load_registry_targets_sharding_partitions_deterministically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = pathlib.Path(tmp) / "registry.json"
            reg_path.write_text(
                json.dumps([{"id": f"1500{i:04d}", "source": {}} for i in range(10)]),
                encoding="utf-8",
            )
            full = [t["spec_id"] for t in COLLECTOR.load_registry_targets(reg_path)]
            shards = [
                [t["spec_id"] for t in COLLECTOR.load_registry_targets(reg_path, shard_index=idx, shard_count=4)]
                for idx in range(4)
            ]
            combined = [sid for shard in shards for sid in shard]
            self.assertEqual(sorted(combined), full)
            self.assertEqual(len(combined), len(set(combined)))
            self.assertEqual([len(s) for s in shards], [3, 3, 2, 2])
            with self.assertRaises(ValueError):
                COLLECTOR.load_registry_targets(reg_path, shard_index=4, shard_count=4)
            with self.assertRaises(ValueError):
                COLLECTOR.load_registry_targets(reg_path, shard_index=0, shard_count=0)

    def test_merge_shard_outputs_combines_entries_and_enforces_error_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            reg_path = root / "registry.json"
            reg_path.write_text(
                json.dumps([{"id": f"1500{i:04d}", "source": {}} for i in range(4)]),
                encoding="utf-8",
            )

            def ok_fetcher(url: str) -> tuple[int, str]:
                return 200, json.dumps({"name": "테스트 API", "license": "공공누리 제1유형"})

            def failing_fetcher(url: str) -> tuple[int, str]:
                return 503, "unavailable"

            # Passing merge (0% errors across 2 shards)
            shards_ok = root / "shards_ok"
            for idx in range(2):
                sdir = shards_ok / f"shard-{idx}"
                rc, _ = COLLECTOR.run_collection_pipeline(
                    registry_path=reg_path,
                    observations_input=None,
                    baseline_path=None,
                    output_catalog=sdir / "data-go-kr.source-rights.v1.json",
                    output_diff=sdir / "source-rights-diff.v1.json",
                    shard_index=idx,
                    shard_count=2,
                    write_partial_catalog=True,
                    retries=0,
                    retry_delay=0.0,
                    generated_at="2026-12-23T00:00:00Z",
                    fetcher=ok_fetcher,
                )
                self.assertEqual(rc, 0)

            rc_merge_ok, diff_ok = COLLECTOR.merge_shard_outputs(
                shards_ok,
                baseline_path=None,
                output_catalog=root / "merged_ok" / "data-go-kr.source-rights.v1.json",
                output_diff=root / "merged_ok" / "source-rights-diff.v1.json",
                schema_path=ROOT / "schemas" / "datapan.source-rights.v1.schema.json",
                validate=True,
                generated_at="2026-12-23T00:00:00Z",
            )
            self.assertEqual(rc_merge_ok, 0)
            self.assertEqual(diff_ok["observation_stats"]["total_targets"], 4)
            self.assertEqual(diff_ok["observation_stats"]["observed_entries"], 4)
            self.assertEqual(diff_ok["observation_stats"]["fetch_error_count"], 0)

            # Failing merge (50% errors > 5% guard across 2 shards)
            shards_fail = root / "shards_fail"
            rc0, _ = COLLECTOR.run_collection_pipeline(
                registry_path=reg_path,
                observations_input=None,
                baseline_path=None,
                output_catalog=shards_fail / "shard-0" / "data-go-kr.source-rights.v1.json",
                output_diff=shards_fail / "shard-0" / "source-rights-diff.v1.json",
                shard_index=0,
                shard_count=2,
                write_partial_catalog=True,
                retries=0,
                retry_delay=0.0,
                generated_at="2026-12-23T00:00:00Z",
                fetcher=ok_fetcher,
            )
            rc1, _ = COLLECTOR.run_collection_pipeline(
                registry_path=reg_path,
                observations_input=None,
                baseline_path=None,
                output_catalog=shards_fail / "shard-1" / "data-go-kr.source-rights.v1.json",
                output_diff=shards_fail / "shard-1" / "source-rights-diff.v1.json",
                shard_index=1,
                shard_count=2,
                write_partial_catalog=True,
                retries=0,
                retry_delay=0.0,
                generated_at="2026-12-23T00:00:00Z",
                fetcher=failing_fetcher,
            )
            self.assertEqual(rc0, 0)
            self.assertEqual(rc1, 2)
            self.assertTrue((shards_fail / "shard-1" / "data-go-kr.source-rights.v1.json").is_file())

            rc_merge_fail, diff_fail = COLLECTOR.merge_shard_outputs(
                shards_fail,
                baseline_path=None,
                output_catalog=root / "merged_fail" / "data-go-kr.source-rights.v1.json",
                output_diff=root / "merged_fail" / "source-rights-diff.v1.json",
                schema_path=ROOT / "schemas" / "datapan.source-rights.v1.schema.json",
                validate=True,
                generated_at="2026-12-23T00:00:00Z",
            )
            self.assertEqual(rc_merge_fail, 2)
            self.assertEqual(diff_fail["status"], "failed_error_threshold")
            self.assertEqual(diff_fail["observation_stats"]["total_targets"], 4)
            self.assertEqual(diff_fail["observation_stats"]["fetch_error_count"], 2)
            self.assertFalse((root / "merged_fail" / "data-go-kr.source-rights.v1.json").exists())

    def test_merge_shard_outputs_rejects_missing_or_duplicate_shards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            reg_path = root / "registry.json"
            reg_path.write_text(
                json.dumps([{"id": f"1500{i:04d}", "source": {}} for i in range(4)]),
                encoding="utf-8",
            )

            def ok_fetcher(url: str) -> tuple[int, str]:
                return 200, json.dumps({"name": "테스트 API", "license": "공공누리 제1유형"})

            shards = root / "shards"
            for idx in range(2):
                sdir = shards / f"shard-{idx}"
                rc, _ = COLLECTOR.run_collection_pipeline(
                    registry_path=reg_path,
                    observations_input=None,
                    baseline_path=None,
                    output_catalog=sdir / "data-go-kr.source-rights.v1.json",
                    output_diff=sdir / "source-rights-diff.v1.json",
                    shard_index=idx,
                    shard_count=2,
                    write_partial_catalog=True,
                    retries=0,
                    retry_delay=0.0,
                    generated_at="2026-12-26T00:00:00Z",
                    fetcher=ok_fetcher,
                )
                self.assertEqual(rc, 0)

            rc, diff = COLLECTOR.merge_shard_outputs(
                shards,
                baseline_path=None,
                output_catalog=root / "merged" / "data-go-kr.source-rights.v1.json",
                output_diff=root / "merged" / "source-rights-diff.v1.json",
                schema_path=ROOT / "schemas" / "datapan.source-rights.v1.schema.json",
                validate=True,
                generated_at="2026-12-26T00:00:00Z",
                expected_shards=2,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(diff["observation_stats"]["total_targets"], 4)

            with self.assertRaisesRegex(ValueError, r"Shard count mismatch.*expected 3, got 2"):
                COLLECTOR.merge_shard_outputs(
                    shards,
                    baseline_path=None,
                    output_catalog=root / "missing" / "data-go-kr.source-rights.v1.json",
                    output_diff=root / "missing" / "source-rights-diff.v1.json",
                    generated_at="2026-12-26T00:00:00Z",
                    expected_shards=3,
                )

            missing_root = root / "missing-root"
            shutil.copytree(shards / "shard-0", missing_root / "shard-0")
            with self.assertRaisesRegex(ValueError, "Expected 2 shard catalogs"):
                COLLECTOR.merge_shard_outputs(
                    missing_root,
                    baseline_path=None,
                    output_catalog=root / "missing-root-out" / "data-go-kr.source-rights.v1.json",
                    output_diff=root / "missing-root-out" / "source-rights-diff.v1.json",
                    generated_at="2026-12-26T00:00:00Z",
                    expected_shards=2,
                )

            duplicate_root = root / "duplicate-root"
            shutil.copytree(shards / "shard-0", duplicate_root / "shard-a")
            shutil.copytree(shards / "shard-0", duplicate_root / "shard-b")
            with self.assertRaisesRegex(ValueError, "Duplicate shard index 0"):
                COLLECTOR.merge_shard_outputs(
                    duplicate_root,
                    baseline_path=None,
                    output_catalog=root / "duplicate-out" / "data-go-kr.source-rights.v1.json",
                    output_diff=root / "duplicate-out" / "source-rights-diff.v1.json",
                    generated_at="2026-12-26T00:00:00Z",
                    expected_shards=2,
                )


if __name__ == "__main__":
    unittest.main()
