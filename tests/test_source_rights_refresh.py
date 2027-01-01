"""Unit tests for Step 1A source-rights collector, diff sensor, and public catalog index builder."""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import pathlib
import shutil
import tempfile
import threading
import time
import unittest
from typing import Any

from tests.rights_fixture import bound_inputs, snapshot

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


class _MockSourceRightsHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path.startswith("/ok/"):
            body = json.dumps(
                {"identifier": self.path.split("/")[-1], "name": "테스트 API", "license": "공공누리 제1유형"},
                ensure_ascii=False,
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/slow":
            self.server.release_event.wait(5)
            return
        if self.path == "/trickle":
            body_len = 4000
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(body_len))
            self.end_headers()
            try:
                for _ in range(body_len):
                    if self.server.release_event.is_set():
                        return
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.02)
            except (BrokenPipeError, ConnectionResetError):
                return
            return
        if self.path == "/chunked-trickle":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for _ in range(200):
                    if self.server.release_event.is_set():
                        return
                    self.wfile.write(b"1\r\nx\r\n")
                    self.wfile.flush()
                    time.sleep(0.02)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
            return
        if self.path == "/large":
            body = b'{"x":"' + b"a" * 4096 + b'"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/large-chunked":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            chunk = b"a" * 320
            try:
                for _ in range(10):
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


class _MockSourceRightsServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.release_event = threading.Event()


@contextlib.contextmanager
def _mock_source_rights_server():
    server = _MockSourceRightsServer(("127.0.0.1", 0), _MockSourceRightsHandler)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.release_event.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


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
    def test_conflicting_shards_never_issue_a_hosted_snapshot(self):
        stamp = "2026-12-26T08:30:00Z"
        hosted = GENERATOR.normalize_observation_record(
            {"spec_id": "15157820", "license_raw": "제한없음", "is_free": True},
            default_observed_at=stamp,
        )
        byo = hosted | {"third_party_rights": True}

        def policy(row):
            return INDEX_BUILDER.derive_distribution_policy(row, now=stamp)[0]

        self.assertEqual([policy(byo), policy(hosted)], ["byo_local_only", "hosted_pack_ok"])
        for a, b in ((byo, hosted), (hosted, byo), (hosted, hosted), (byo, hosted | {"provider": "other"})):
            with self.subTest(order=(policy(a), policy(b))), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                shards = root / "shards"
                for i, entry in enumerate((a, b)):
                    folder = shards / str(i)
                    folder.mkdir(parents=True)
                    doc = GENERATOR.build_source_rights_catalog([entry], generated_at=stamp)
                    diff = COLLECTOR.compute_source_rights_diff(None, doc, generated_at=stamp)
                    diff["shard"] = dict(index=i, count=2, target_count=1, status="complete", unprocessed_targets=0)
                    (folder / "data-go-kr.source-rights.v1.json").write_text(json.dumps(doc))
                    (folder / "source-rights-diff.v1.json").write_text(json.dumps(diff))
                out, pin, report = root / "out", root / "out.sha256", root / "report"
                for previous in (False, True):
                    files = (out, pin, report)
                    if previous:
                        for path in files:
                            path.write_bytes(b"previous")
                    with self.assertRaisesRegex(ValueError, "duplicate spec_id"):
                        COLLECTOR.merge_shard_outputs(shards, baseline_path=None, output_catalog=out,
                                                      output_diff=report, expected_shards=2, generated_at=stamp)
                        self.fail(policy(json.loads(out.read_bytes())["entries"][0]))
                    for path in files:
                        self.assertEqual(path.read_bytes() if path.exists() else None, b"previous" if previous else None)
                self.assertEqual(COLLECTOR.list_incomplete_shards(shards, 2), [0, 1])

    def test_duplicate_targets_rejected_before_selection_or_fetch(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry = root / "registry.json"
        registry.write_text(json.dumps([{"id": "1"}, {"id": "2"}, {"id": "2"}]))
        with self.assertRaisesRegex(ValueError, "duplicate id"):
            COLLECTOR.load_registry_targets(registry, spec_ids={"1"}, limit=1, shard_count=2)
        calls = []
        with self.assertRaisesRegex(ValueError, "duplicate spec_id"):
            COLLECTOR.collect_observations(
                [{"spec_id": "1", "source_url": "unused"}] * 2,
                observed_at="2026-12-26T08:30:00Z", provider="data.go.kr",
                gen=GENERATOR, fetcher=calls.append, retries=0,
            )
        self.assertEqual(calls, [])

    def test_ambiguous_offline_observations_and_baselines(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        stamp = "2026-12-26T08:30:00Z"
        pair = [{"spec_id": "1"}, {"list_id": "1"}]
        for suffix, text in (
            ("json", '{"dataset_id":"1"}'),
            ("json", '{"dataset_id":"2","spec_id":"1"}'),
            ("json", json.dumps(pair)), ("json", json.dumps({"entries": pair})),
            ("jsonl", "\n".join(map(json.dumps, pair))),
            ("json", '{"spec_id":"1","list_id":"2"}'),
            ("jsonl", '{"spec_id":"1","spec_id":"2"}'),
            ("json", '{"entries":[],"entries":[]}'),
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                path = root / ("input." + suffix)
                path.write_text(text)
                GENERATOR.load_observations(path, default_observed_at=stamp, provider="data.go.kr")

        row = GENERATOR.normalize_observation_record(pair[0], default_observed_at=stamp)
        good = GENERATOR.build_source_rights_catalog([row], generated_at=stamp)
        bad = good | {"entries": [row, row], "entry_count": 2}
        COLLECTOR.compute_source_rights_diff(good, good, generated_at=stamp)
        for before, after in ((bad, good), (good, bad)):
            with self.assertRaisesRegex(ValueError, "duplicate spec_id"):
                COLLECTOR.compute_source_rights_diff(before, after, generated_at=stamp)
        baseline, source = root / "baseline", root / "source"
        baseline.write_text(json.dumps(bad))
        source.write_text(json.dumps(pair[0]))
        out, report = root / "out", root / "report"
        out.write_bytes(b"previous")
        with self.assertRaisesRegex(ValueError, "duplicate spec_id"):
            COLLECTOR.run_collection_pipeline(
                registry_path=None, observations_input=source, baseline_path=baseline,
                output_catalog=out, output_diff=report,
            )
        self.assertEqual(out.read_bytes(), b"previous")
        self.assertFalse(report.exists())

    def test_pin_first_retry_and_immutable_generation(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "rights.json"
            pin = path.with_name("rights.json.sha256")
            write = COLLECTOR.atomic_output.write_locked

            def interrupt(target, raw, directory):
                if target == path:
                    raise InterruptedError
                write(target, raw, directory)

            with patch.object(COLLECTOR.atomic_output, "write_locked", interrupt), self.assertRaises(InterruptedError):
                COLLECTOR._write_catalog(path, {}, complete=True)
            self.assertFalse(path.exists())
            self.assertTrue(pin.exists())
            COLLECTOR._write_catalog(path, {}, complete=True)
            before = path.read_bytes(), pin.read_bytes()
            for complete in (False, True):
                with self.assertRaisesRegex(ValueError, "pinned"):
                    COLLECTOR._write_catalog(path, {"changed": True}, complete=complete)
                self.assertEqual((path.read_bytes(), pin.read_bytes()), before)

    def test_invalid_response_identity_is_not_retried(self):
        from unittest import mock

        for body in ('{}', '[]', '{"identifier":"2"}', '{"identifier":"2","identifier":"1"}'):
            with self.subTest(body=body):
                fetch = mock.Mock(side_effect=[(200, body), (200, '{"identifier":"1"}')])
                with self.assertRaises(ValueError):
                    COLLECTOR.collect_observations(
                        [{"spec_id": "1", "source_url": "unused"}],
                        observed_at="2026-12-26T08:30:00Z", provider="data.go.kr",
                        gen=GENERATOR, fetcher=fetch, retries=1, retry_delay=0,
                    )
                fetch.assert_called_once_with("unused")

    def test_mixed_shard_quarantines_ambiguous_responses_without_retry(self):
        stamp = "2026-12-26T08:30:00Z"
        safe = {"@type": "Dataset", "license": "제한없음", "isAccessibleForFree": True}
        ambiguous = {
            "15000001": json.dumps(safe),
            "15000003": ('{"identifier":"other","identifier":"15000003",'
                         '"license":"제한없음","isAccessibleForFree":true}'),
        }
        keys = [f"1500000{i}" for i in range(1, 6)]
        calls = []

        def fetch(url):
            key = url.split("/")[-2]
            calls.append(key)
            return 200, ambiguous.get(key, json.dumps(safe | {"identifier": key}))

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            registry = root / "registry.json"
            registry.write_text(json.dumps([{"id": key, "source": {}} for key in keys]))
            baseline = root / "baseline.json"
            original = json.dumps(snapshot([
                GENERATOR.parse_catalog_jsonld(key, safe | {"identifier": key}, observed_at=stamp)
                for key in keys
            ], stamp))
            baseline.write_text(original)
            shards = root / "shards"
            for index in range(2):
                folder = shards / str(index)
                code, diff = COLLECTOR.run_collection_pipeline(
                    registry_path=registry, observations_input=None,
                    baseline_path=baseline if index == 0 else None,
                    output_catalog=folder / "data-go-kr.source-rights.v1.json",
                    output_diff=folder / "source-rights-diff.v1.json",
                    generated_at=stamp, fetcher=fetch, workers=3, retries=2, retry_delay=0,
                    connectivity_failure_min_samples=2, write_partial_catalog=True, validate=True,
                    shard_index=index, shard_count=2, quarantine_ambiguous=True,
                )
                self.assertEqual(code, 2 if index == 0 else 0)
                self.assertEqual(diff["shard"]["status"], "complete")
                self.assertEqual(diff["requires_review"], index == 0)
                self.assertEqual(diff["last_good_preserved"], index == 0)
                self.assertFalse(list(folder.glob("*.sha256")))
            self.assertCountEqual(calls, keys)
            self.assertEqual(COLLECTOR.list_incomplete_shards(shards, 2), [])
            merged = root / "merged.json"
            code, report = COLLECTOR.merge_shard_outputs(
                shards, baseline_path=baseline, expected_shards=2, output_catalog=merged,
                output_diff=root / "diff.json", generated_at=stamp, validate=True,
            )
            self.assertEqual(code, 2)
            self.assertEqual(report["status"], "failed_error_threshold")
            self.assertTrue(report["last_good_preserved"])
            self.assertEqual(baseline.read_text(), original)
            self.assertFalse(merged.exists() or merged.with_suffix(".json.sha256").exists())
            stats = report["observation_stats"]
            self.assertEqual(stats["observed_entries"] + stats["fetch_error_count"], 5)
            self.assertEqual(stats["quarantined_ambiguous_count"], 2)
            self.assertEqual(stats["error_rate"], 0.4)
            self.assertEqual(report["change_counts"]["ok_to_error"], 2)
            self.assertEqual({row["spec_id"] for row in report["quarantined_ambiguous"]}, set(ambiguous))
            for row in report["quarantined_ambiguous"]:
                self.assertIn(row["spec_id"], row["source_url"])
                self.assertEqual(row["reason"], "ambiguous_evidence")

    def test_error_budget_combines_transport_and_quarantine_without_double_counting(self):
        stamp = "2026-12-26T08:30:00Z"
        catalog = snapshot([{"spec_id": str(i), "fetch_status": "error" if i == 0 else "not_found"}
                            for i in range(39)], stamp)
        for failures, expected in ((1, "ok"), (2, "failed_error_threshold")):
            diff = COLLECTOR.compute_source_rights_diff(
                None, catalog, generated_at=stamp, fetch_error_count=failures, total_targets=39 + failures,
            )
            self.assertEqual(diff["status"], expected)
            stats = diff["observation_stats"]
            self.assertEqual(stats["error_rate"], (1 + failures) / (39 + failures))
            self.assertEqual(stats["observed_entries"] + stats["fetch_error_count"], stats["total_targets"])

    def test_limit_quarantine_hard_timeout_and_no_retry(self):
        from unittest.mock import patch

        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry = root / "registry.json"
        registry.write_text(json.dumps([{"id": str(i)} for i in range(7)]))
        folder = root / "shard"
        catalog = folder / "data-go-kr.source-rights.v1.json"
        report = folder / "source-rights-diff.v1.json"
        bodies = ['[]', '{"identifier":"wrong"}'] * 3
        with patch.object(COLLECTOR, "default_http_fetch", side_effect=[(200, b) for b in bodies]) as fetch:
            with contextlib.redirect_stdout(io.StringIO()):
                code = COLLECTOR.main([
                    "--registry", str(registry), "--limit", "6", "--quarantine-ambiguous",
                    "--write-partial-catalog", "--target-hard-timeout", "2", "--retry-delay", "0",
                    "--output-catalog", str(catalog), "--output-diff", str(report),
                ])
        self.assertEqual(fetch.call_count, 6)
        self.assertEqual(code, 2)
        diff = json.loads(report.read_text())
        self.assertEqual(diff["status"], "failed_error_threshold")
        self.assertEqual(diff["observation_stats"]["error_rate"], 1)
        self.assertEqual(diff["observation_stats"]["quarantined_ambiguous_count"], 6)
        self.assertEqual(COLLECTOR.list_incomplete_shards(root, 1), [])
        self.assertFalse(list(folder.glob("*.sha256")))

    def test_below_threshold_quarantine_stays_byo_in_pinned_consumers(self):
        from datetime import datetime
        from rights_snapshot import load_rights_snapshot

        stamp = "2026-12-26T08:30:00Z"
        now = datetime.fromisoformat(stamp)
        keys = [str(15000000 + i) for i in range(25)]
        rows = [{"id": key, "provider": "data.go.kr", "title": key,
                 "source": {"raw": {"api_type": "REST"}},
                 "operations": [{"name": "query", "endpoint": f"https://apis.data.go.kr/test/{key}"}]}
                for key in keys]
        manifest, registry, _ = bound_inputs(self, rows, None)
        root = manifest.parent
        folder = root / "shards" / "0"

        def fetch(url):
            key = url.split("/")[-2]
            body = {"@type": "Dataset", "license": "제한없음", "isAccessibleForFree": True}
            if key != keys[0]:
                body["identifier"] = key
            return 200, json.dumps(body)

        code, diff = COLLECTOR.run_collection_pipeline(
            registry_path=registry, observations_input=None, baseline_path=None,
            output_catalog=folder / "data-go-kr.source-rights.v1.json",
            output_diff=folder / "source-rights-diff.v1.json", generated_at=stamp,
            fetcher=fetch, quarantine_ambiguous=True, write_partial_catalog=True, validate=True,
        )
        self.assertEqual(code, 0)
        self.assertTrue(diff["requires_review"])
        merged = root / "merged.json"
        code, report = COLLECTOR.merge_shard_outputs(
            folder.parent, baseline_path=None, expected_shards=1, output_catalog=merged,
            output_diff=root / "diff.json", generated_at=stamp, validate=True,
        )
        self.assertEqual(code, 0)
        self.assertTrue(report["requires_review"])
        self.assertEqual(report["observation_stats"]["error_rate"], 0.04)
        self.assertEqual(report["observation_stats"]["quarantined_ambiguous_count"], 1)
        _, admitted, _ = load_rights_snapshot(merged, {r["id"]: r for r in rows}, now)
        rejected = admitted[keys[0]]
        self.assertEqual(rejected["fetch_status"], "error")
        self.assertIsNone(rejected["commercial_ok"])
        self.assertEqual(INDEX_BUILDER.derive_distribution_policy(rejected, now=stamp)[0], "manual_review")
        resolvers = _load_script("generate-dataset-resolvers.py")
        unified = _load_script("build-unified-api-specs.py")
        _, index = resolvers.build_resolver_payloads(manifest, registry=registry, rights_snapshot=merged, now=now)
        specs = unified.compile_data_go_kr(manifest, registry, stamp, source_rights_path=merged, now=now)
        by_id = {row["dataset_id"]: row for row in specs["datasets"]}
        for datasets in (index["datasets"], by_id):
            self.assertEqual(datasets[keys[0]]["distribution_policy"], "byo_local_only")
            self.assertEqual(datasets[keys[1]]["distribution_policy"], "hosted_pack_ok")

    def test_source_identifier_required_before_pinning(self):
        stamp = "2026-12-26T08:30:00Z"
        key = "15157820"
        raw = {"@type": "Dataset", "license": "제한없음", "isAccessibleForFree": True}
        valid = raw | {"identifier": key}
        entry = GENERATOR.parse_catalog_jsonld(key, valid, observed_at=stamp)
        self.assertEqual(INDEX_BUILDER.derive_distribution_policy(entry, now=stamp)[0], "hosted_pack_ok")
        for fields in ({}, {"identifier": "99999999"}, {"identifier": " "}, {"identifier": int(key)},
                       {"identifier": key + " "}, {"spec_id": key}, {"identifier": key, "list_id": "2"},
                       {"identifier": key, "dataset_id": "2"}):
            with self.subTest(fields=fields), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                registry = root / "registry"
                registry.write_text(json.dumps([{"id": key}, {"id": "15125364"}]))
                out, pin, report = root / "rights", root / "rights.sha256", root / "diff"

                def fetch(url):
                    response = raw | fields if key in url else raw | {"identifier": "15125364"}
                    return 200, json.dumps(response)

                for partial in (False, True):
                    if partial:
                        out.write_bytes(b"previous")
                    with self.assertRaisesRegex(ValueError, "identifier"):
                        COLLECTOR.run_collection_pipeline(
                            registry_path=registry, observations_input=None, baseline_path=None,
                            output_catalog=out, output_diff=report, generated_at=stamp,
                            fetcher=fetch, retries=1, retry_delay=0, max_error_rate=0.75,
                            write_partial_catalog=partial,
                        )
                        self.fail(f"accepted source response; pin={pin.exists()}")
                    self.assertFalse(pin.exists() or report.exists())
                    self.assertEqual(out.read_bytes() if out.exists() else None, b"previous" if partial else None)
        with self.assertRaisesRegex(ValueError, "identifier"):
            GENERATOR.normalize_observation_record(raw | {"spec_id": key}, default_observed_at=stamp)

    def test_live_collection_handles_200_404_and_writes_validated_catalog(self) -> None:
        responses = {
            "https://www.data.go.kr/catalog/15000001/openapi.json": (
                200,
                json.dumps(
                    {
                        "identifier": "15000001",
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
                        "identifier": "15000002",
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
                        "identifier": "15000003",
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
            self.assertEqual(out_cat.with_name("rights.json.sha256").read_text().strip(),
                             hashlib.sha256(out_cat.read_bytes()).hexdigest())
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

        m, r, sr = bound_inputs(self, specs, rights_catalog)
        index_doc = INDEX_BUILDER.build_public_catalog_index(
            r, sr, operation_manifest_path=m,
            now="2026-12-09T09:00:00Z",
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

        self.assertEqual(by_id["15000003"]["distribution_policy"], "byo_local_only")
        self.assertEqual(by_id["15000003"]["available_zones"], ["zone_a_byo"])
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
        self.assertEqual(index_doc["summary"]["zone_b_hosted_eligible"], 1)
        self.assertEqual(index_doc["summary"]["byo_local_only"], 2)
        self.assertNotIn("hosted_verbatim_only", index_doc["summary"]["by_distribution_policy"])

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

    def test_missing_unverified_or_prohibited_rights_never_promote_hosted(self) -> None:
        base = {
            "fetch_status": "ok",
            "license_code": "kogl_1",
            "is_free": True,
            "commercial_ok": True,
            "derivative_ok": True,
            "third_party_rights": False,
        }
        self.assertEqual(
            INDEX_BUILDER.derive_distribution_policy(base),
            ("hosted_pack_ok", ["zone_a_byo", "zone_b_hosted_eligible"]),
        )

        # Unknown third-party status must not slip through the verbatim-only path.
        verbatim_missing_third_party = {
            **base,
            "derivative_ok": False,
            "third_party_rights": None,
        }
        self.assertEqual(
            INDEX_BUILDER.derive_distribution_policy(verbatim_missing_third_party),
            ("manual_review", ["zone_a_byo"]),
        )
        del verbatim_missing_third_party["third_party_rights"]
        self.assertEqual(
            INDEX_BUILDER.derive_distribution_policy(verbatim_missing_third_party),
            ("manual_review", ["zone_a_byo"]),
        )

        for license_code in (
            None,
            "",
            "   ",
            "missing",
            "other",
            "unknown",
            "COPYRIGHT_ART7",
            "KOGL_1",
        ):
            with self.subTest(license_code=license_code):
                self.assertEqual(
                    INDEX_BUILDER.derive_distribution_policy(
                        {**base, "license_code": license_code}
                    ),
                    ("manual_review", ["zone_a_byo"]),
                )

        for field, value in (
            ("third_party_rights", None),
            ("commercial_ok", None),
            ("derivative_ok", None),
            ("is_free", None),
            ("fetch_status", None),
        ):
            with self.subTest(field=field):
                self.assertEqual(
                    INDEX_BUILDER.derive_distribution_policy({**base, field: value}),
                    ("manual_review", ["zone_a_byo"]),
                )

        for prohibited in ("kogl_2", "kogl_4", "cc_by_nc_sa"):
            with self.subTest(prohibited=prohibited):
                self.assertEqual(
                    INDEX_BUILDER.derive_distribution_policy(
                        {**base, "license_code": prohibited}
                    ),
                    ("byo_local_only", ["zone_a_byo"]),
                )

        for derivative in (True, False):
            self.assertEqual(
                INDEX_BUILDER.derive_distribution_policy(
                    {**base, "license_code": "kogl_3", "derivative_ok": derivative}
                ),
                ("byo_local_only", ["zone_a_byo"]),
            )

    def test_public_reasons_follow_observations_not_dataset_ids(self) -> None:
        stamp = "2026-12-27T00:00:00Z"
        entries = []
        for suffix, code, derivative in [(1, "kogl_0", True), (2, "kogl_3", False), (3, "kogl_0", True)]:
            key = f"1500000{suffix}"
            entries.append({
                "spec_id": key, "provider": "data.go.kr", "observed_at": stamp,
                "source_url": f"https://www.data.go.kr/catalog/{key}/openapi.json",
                "fetch_status": "ok", "license_code": code, "license_raw": code,
                "license_url": "", "third_party_rights": suffix == 3,
                "commercial_ok": True, "derivative_ok": derivative, "is_free": True,
                "update_cycle": None, "modified_at": None,
            })
        manifest, registry, rights = bound_inputs(self, _sample_registry_specs(), snapshot(entries, stamp))
        doc = INDEX_BUILDER.build_public_catalog_index(
            registry, rights, operation_manifest_path=manifest, now=stamp, generated_at=stamp,
        )
        rows = {row["id"]: row for row in doc["datasets"]}
        for key, message in [("15000001", "자유이용 자료. 현재 직접 조회만 제공"),
                             ("15000002", "원자료 변경이 금지되어 정제본 제공 제외")]:
            row = rows[key]
            self.assertEqual(row["distribution_policy"], "byo_local_only")
            self.assertEqual(row["available_zones"], ["zone_a_byo"])
            self.assertEqual(row["distribution_reason"], "license_not_whitelisted")
            self.assertEqual(row["distribution_reason_ko"], message)
        self.assertEqual(rows["15000003"]["distribution_reason"], "third_party_rights")
        self.assertIsNone(rows["15000003"]["distribution_reason_ko"])
        deleted = INDEX_BUILDER.derive_distribution_decision({"fetch_status": "not_found"})
        self.assertEqual(deleted, ("upstream_deleted", [], "not_found", None))

    def test_registry_rights_decision_cases_are_exact(self) -> None:
        specs = _sample_registry_specs()
        rights_entries = [
            {
                "spec_id": "15000001",
                "provider": "data.go.kr",
                "source_url": "https://www.data.go.kr/catalog/15000001/openapi.json",
                "fetch_status": "ok",
                "license_code": "kogl_1",
                "license_raw": "공공누리 제1유형(출처표시)",
                "license_url": "https://www.kogl.or.kr/info/licenseType1.do",
                "third_party_rights": False,
                "commercial_ok": True,
                "derivative_ok": True,
                "is_free": True,
                "update_cycle": None,
                "modified_at": None,
                "observed_at": "2026-12-27T00:00:00Z",
            },
            {
                "spec_id": "15000002",
                "provider": "data.go.kr",
                "source_url": "https://www.data.go.kr/catalog/15000002/openapi.json",
                "fetch_status": "ok",
                "license_code": "other",
                "license_raw": "미확인 라이선스",
                "license_url": "",
                "third_party_rights": None,
                "commercial_ok": None,
                "derivative_ok": None,
                "is_free": True,
                "update_cycle": None,
                "modified_at": None,
                "observed_at": "2026-12-27T00:00:00Z",
            },
            {
                "spec_id": "15000003",
                "provider": "data.go.kr",
                "source_url": "https://www.data.go.kr/catalog/15000003/openapi.json",
                "fetch_status": "ok",
                "license_code": "kogl_4",
                "license_raw": "공공누리 제4유형(출처표시+상업적이용금지+변경금지)",
                "license_url": "https://www.kogl.or.kr/info/licenseType4.do",
                "third_party_rights": False,
                "commercial_ok": False,
                "derivative_ok": False,
                "is_free": True,
                "update_cycle": None,
                "modified_at": None,
                "observed_at": "2026-12-27T00:00:00Z",
            },
        ]
        stamp = "2026-12-27T00:00:00Z"
        manifest, registry, rights = bound_inputs(self, specs, snapshot(rights_entries, stamp))
        index_doc = INDEX_BUILDER.build_public_catalog_index(
            registry, rights, operation_manifest_path=manifest, now=stamp, generated_at=stamp,
        )
        by_id = {row["id"]: row for row in index_doc["datasets"]}
        self.assertEqual(by_id["15000001"]["distribution_reason"], "cleared")
        self.assertEqual(by_id["15000002"]["distribution_reason"], "license_unknown")
        self.assertEqual(by_id["15000003"]["distribution_reason"], "commercial_not_ok")
        self.assertEqual(by_id["15000004"]["distribution_reason"], "rights_unobserved")
        self.assertTrue(all(row["distribution_reason_ko"] is None for row in by_id.values()))
        self.assertEqual(
            (
                by_id["15000001"]["distribution_policy"],
                by_id["15000001"]["available_zones"],
            ),
            ("hosted_pack_ok", ["zone_a_byo", "zone_b_hosted_eligible"]),
        )
        self.assertEqual(
            (
                by_id["15000002"]["distribution_policy"],
                by_id["15000002"]["available_zones"],
            ),
            ("manual_review", ["zone_a_byo"]),
        )
        self.assertEqual(
            (
                by_id["15000003"]["distribution_policy"],
                by_id["15000003"]["available_zones"],
            ),
            ("byo_local_only", ["zone_a_byo"]),
        )
        self.assertEqual(
            (
                by_id["15000004"]["distribution_policy"],
                by_id["15000004"]["available_zones"],
            ),
            ("manual_review", ["zone_a_byo"]),
        )
        self.assertEqual(
            by_id["15000004"]["rights"],
            {
                "fetch_status": "unobserved",
                "license_code": "missing",
                "license_raw": None,
                "license_url": None,
                "commercial_ok": None,
                "derivative_ok": None,
                "third_party_rights": None,
                "is_free": None,
                "update_cycle": None,
                "modified_at": None,
                "observed_at": None,
            },
        )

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
                        "identifier": "15009999",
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
        self.assertEqual(sig_fetch.parameters["timeout"].default, 20.0)
        self.assertEqual(sig_fetch.parameters["connect_timeout"].default, 4.0)
        self.assertEqual(sig_fetch.parameters["read_timeout"].default, 10.0)
        self.assertEqual(sig_fetch.parameters["max_response_bytes"].default, 1024 * 1024)

        sig_collect = inspect.signature(COLLECTOR.collect_observations)
        self.assertEqual(sig_collect.parameters["workers"].default, 6)
        self.assertEqual(sig_collect.parameters["retries"].default, 2)
        self.assertEqual(sig_collect.parameters["progress_interval"].default, 0)
        self.assertEqual(sig_collect.parameters["progress_interval_seconds"].default, 0.0)
        self.assertIsNone(sig_collect.parameters["target_hard_timeout"].default)
        self.assertEqual(
            sig_collect.parameters["connectivity_failure_min_samples"].default, 0
        )

        sig_pipeline = inspect.signature(COLLECTOR.run_collection_pipeline)
        self.assertEqual(sig_pipeline.parameters["retries"].default, 2)
        self.assertEqual(sig_pipeline.parameters["timeout"].default, 20.0)
        self.assertEqual(sig_pipeline.parameters["connect_timeout"].default, 4.0)
        self.assertEqual(sig_pipeline.parameters["read_timeout"].default, 10.0)
        self.assertEqual(
            sig_pipeline.parameters["max_response_bytes"].default, 1024 * 1024
        )
        self.assertIsNone(sig_pipeline.parameters["target_hard_timeout"].default)
        self.assertEqual(
            sig_pipeline.parameters["connectivity_failure_min_samples"].default, 20
        )
        self.assertEqual(sig_pipeline.parameters["max_error_rate"].default, 0.05)

    def test_collect_observations_emits_periodic_progress_snapshots(self) -> None:
        stream = io.StringIO()
        targets = [
            {"spec_id": f"1500000{i}", "source_url": f"https://www.data.go.kr/catalog/1500000{i}/openapi.json"}
            for i in range(1, 4)
        ]

        def ok_fetcher(url: str) -> tuple[int, str]:
            return 200, json.dumps({"identifier": url.split("/")[-2], "name": "테스트 API", "license": "공공누리 제1유형"})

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
        self.assertIn("active_targets", progress[-1])
        self.assertIn("last_error", progress[-1])

    def test_source_rights_workflow_bounds_shards_and_requires_complete_set(self) -> None:
        workflow = (ROOT / ".github/workflows/source-rights-refresh.yml").read_text(encoding="utf-8")
        self.assertEqual(workflow.count("--quarantine-ambiguous"), 4)
        self.assertIn("jq -r .requires_review", workflow)
        self.assertIn("jq -r .observation_stats.quarantined_ambiguous_count", workflow)
        matrix_line = next(line for line in workflow.splitlines() if "shard: ${{" in line)
        self.assertIn(
            "'[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]'",
            matrix_line,
        )
        for fragment in (
            "timeout-minutes: 90",
            "max-parallel: 4",
            "SHARD_COUNT=16",
            "--timeout 20",
            "--connect-timeout 4",
            "--read-timeout 10",
            "--max-response-bytes 1048576",
            "--retries 2",
            "--target-hard-timeout 40",
            "--connectivity-failure-min-samples 20",
            "--progress-interval 50",
            "--progress-interval-seconds 30",
            '--expected-shards "${SHARD_COUNT}"',
            "--list-incomplete-shards",
            "--write-partial-catalog",
            "--validate",
            "overwrite: true",
            "plan-shard-retries-1",
            "retry-observe-shard-1",
            "plan-shard-retries-2",
            "retry-observe-shard-2",
            "plan-shard-retries-3",
            "retry-observe-shard-3",
        ):
            self.assertIn(fragment, workflow)

    def test_bounded_http_fetch_enforces_deadlines_and_byte_cap(self) -> None:
        with _mock_source_rights_server() as base:
            status, body = COLLECTOR.default_http_fetch(
                f"{base}/ok/15000001",
                timeout=1.0,
                connect_timeout=0.2,
                read_timeout=0.2,
                max_response_bytes=4096,
            )
            self.assertEqual(status, 200)
            self.assertIn("테스트 API", body)

            for path in ("/slow", "/trickle", "/chunked-trickle"):
                started = time.monotonic()
                with self.assertRaisesRegex(
                    TimeoutError, r"timeout|deadline|timed out"
                ):
                    COLLECTOR.default_http_fetch(
                        f"{base}{path}",
                        timeout=0.4,
                        connect_timeout=0.2,
                        read_timeout=0.2,
                        max_response_bytes=10000,
                    )
                self.assertLess(
                    time.monotonic() - started,
                    2.0,
                    f"{path} did not time out promptly",
                )

            for path in ("/large", "/large-chunked"):
                started = time.monotonic()
                with self.assertRaisesRegex(ValueError, "max_response_bytes"):
                    COLLECTOR.default_http_fetch(
                        f"{base}{path}",
                        timeout=1.0,
                        connect_timeout=0.2,
                        read_timeout=0.2,
                        max_response_bytes=1024,
                    )
                self.assertLess(time.monotonic() - started, 1.5)

    def test_collection_pipeline_accounts_mock_hanging_and_trickling_errors(self) -> None:
        with _mock_source_rights_server() as base, tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            reg_path = root / "registry.json"
            reg_path.write_text(
                json.dumps(
                    [
                        {"id": "15000001", "source": {"url": f"{base}/ok/15000001"}},
                        {"id": "15000002", "source": {"url": f"{base}/slow"}},
                        {
                            "id": "15000003",
                            "source": {"url": f"{base}/chunked-trickle"},
                        },
                    ]
                ),
                encoding="utf-8",
            )
            started = time.monotonic()
            code, diff = COLLECTOR.run_collection_pipeline(
                registry_path=reg_path,
                observations_input=None,
                baseline_path=None,
                output_catalog=root / "shard" / "data-go-kr.source-rights.v1.json",
                output_diff=root / "shard" / "source-rights-diff.v1.json",
                schema_path=ROOT / "schemas" / "datapan.source-rights.v1.schema.json",
                validate=True,
                workers=3,
                retries=0,
                retry_delay=0.0,
                timeout=0.5,
                connect_timeout=0.2,
                read_timeout=0.2,
                max_response_bytes=10000,
                target_hard_timeout=0.8,
                connectivity_failure_min_samples=20,
                write_partial_catalog=True,
                max_error_rate=0.05,
                generated_at="2026-12-26T00:00:00Z",
            )
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 3.0)
            self.assertEqual(code, 2)
            self.assertEqual(diff["observation_stats"]["total_targets"], 3)
            self.assertEqual(diff["observation_stats"]["observed_entries"], 1)
            self.assertEqual(diff["observation_stats"]["fetch_error_count"], 2)
            self.assertEqual(diff["shard"]["status"], "complete")
            self.assertEqual(diff["status"], "failed_error_threshold")
            self.assertEqual(COLLECTOR.list_incomplete_shards(root, 1), [0])
            self.assertTrue(
                any("timeout" in row["error"] or "deadline" in row["error"] for row in diff["fetch_errors"])
            )

    def test_single_slow_mock_target_does_not_block_shard_and_guard_passes(self) -> None:
        with _mock_source_rights_server() as base, tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            reg_path = root / "registry.json"
            specs = [
                {"id": f"1500{i:04d}", "source": {"url": f"{base}/ok/1500{i:04d}"}}
                for i in range(25)
            ]
            specs.append({"id": "15009999", "source": {"url": f"{base}/slow"}})
            reg_path.write_text(json.dumps(specs), encoding="utf-8")
            started = time.monotonic()
            code, diff = COLLECTOR.run_collection_pipeline(
                registry_path=reg_path,
                observations_input=None,
                baseline_path=None,
                output_catalog=root / "shard" / "data-go-kr.source-rights.v1.json",
                output_diff=root / "shard" / "source-rights-diff.v1.json",
                schema_path=ROOT / "schemas" / "datapan.source-rights.v1.schema.json",
                validate=True,
                workers=4,
                retries=0,
                retry_delay=0.0,
                timeout=0.5,
                connect_timeout=0.2,
                read_timeout=0.2,
                target_hard_timeout=0.8,
                write_partial_catalog=True,
                max_error_rate=0.05,
                generated_at="2026-12-26T00:00:00Z",
            )
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0)
        self.assertEqual(code, 0)
        self.assertEqual(diff["observation_stats"]["total_targets"], 26)
        self.assertEqual(diff["observation_stats"]["observed_entries"], 25)
        self.assertEqual(diff["observation_stats"]["fetch_error_count"], 1)
        self.assertEqual(diff["status"], "ok")

    def test_worker_hard_timeout_unblocks_blocking_fetcher(self) -> None:
        stream = io.StringIO()
        targets = [
            {"spec_id": f"1500000{i}", "source_url": f"https://example.invalid/{i}"}
            for i in range(1, 3)
        ]

        def hanging_fetcher(url: str) -> tuple[int, str]:
            time.sleep(2.0)
            return 200, "{}"

        started = time.monotonic()
        entries, errors = COLLECTOR.collect_observations(
            targets,
            observed_at="2026-12-26T00:00:00Z",
            provider="data.go.kr",
            gen=GENERATOR,
            fetcher=hanging_fetcher,
            workers=2,
            retries=0,
            retry_delay=0.0,
            target_hard_timeout=0.2,
            progress_interval=1,
            progress_interval_seconds=0.05,
            progress_stream=stream,
        )
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(entries, [])
        self.assertEqual(len(errors), 2)
        self.assertTrue(
            all("target_hard_timeout" in row["error"] for row in errors)
        )
        progress = [
            json.loads(line)["source_rights_progress"]
            for line in stream.getvalue().splitlines()
        ]
        self.assertTrue(
            any(
                row.get("last_error")
                and "target_hard_timeout" in row["last_error"].get("error", "")
                for row in progress
            )
        )

    def test_progress_heartbeat_reports_active_target_identity(self) -> None:
        stream = io.StringIO()

        def slow_fetcher(url: str) -> tuple[int, str]:
            time.sleep(0.25)
            return 200, json.dumps({"identifier": url.split("/")[-2], "name": "테스트 API", "license": "공공누리 제1유형"})

        COLLECTOR.collect_observations(
            [
                {
                    "spec_id": "15000001",
                    "source_url": "https://www.data.go.kr/catalog/15000001/openapi.json",
                }
            ],
            observed_at="2026-12-26T00:00:00Z",
            provider="data.go.kr",
            gen=GENERATOR,
            fetcher=slow_fetcher,
            workers=1,
            retries=0,
            retry_delay=0.0,
            target_hard_timeout=1.0,
            progress_interval_seconds=0.05,
            progress_stream=stream,
        )
        progress = [
            json.loads(line)["source_rights_progress"]
            for line in stream.getvalue().splitlines()
        ]
        self.assertTrue(
            any(
                active["spec_id"] == "15000001"
                for row in progress
                for active in row.get("active_targets", [])
            )
        )

    def test_connectivity_abort_marks_shard_incomplete_and_merge_rejects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            reg_path = root / "registry.json"
            reg_path.write_text(
                json.dumps(
                    [
                        {"id": f"1500{i:04d}", "source": {}}
                        for i in range(25)
                    ]
                ),
                encoding="utf-8",
            )

            def failing_fetcher(url: str) -> tuple[int, str]:
                return 503, "unavailable"

            started = time.monotonic()
            code, diff = COLLECTOR.run_collection_pipeline(
                registry_path=reg_path,
                observations_input=None,
                baseline_path=None,
                output_catalog=root / "shards" / "shard-0" / "data-go-kr.source-rights.v1.json",
                output_diff=root / "shards" / "shard-0" / "source-rights-diff.v1.json",
                schema_path=ROOT / "schemas" / "datapan.source-rights.v1.schema.json",
                validate=True,
                workers=1,
                retries=0,
                retry_delay=0.0,
                connectivity_failure_min_samples=3,
                write_partial_catalog=True,
                max_error_rate=0.05,
                progress_stream=io.StringIO(),
                generated_at="2026-12-26T00:00:00Z",
                fetcher=failing_fetcher,
            )
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertEqual(code, 2)
            self.assertEqual(diff["shard"]["status"], "aborted_connectivity")
            self.assertEqual(diff["shard"]["unprocessed_targets"], 22)
            self.assertEqual(diff["observation_stats"]["total_targets"], 25)
            self.assertEqual(diff["observation_stats"]["fetch_error_count"], 25)
            self.assertEqual(
                COLLECTOR.list_incomplete_shards(root / "shards", 1),
                [0],
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                list_code = COLLECTOR.main(
                    [
                        "--list-incomplete-shards",
                        str(root / "shards"),
                        "--expected-shards",
                        "1",
                    ]
                )
            self.assertEqual(list_code, 0)
            self.assertEqual(
                json.loads(output.getvalue()),
                {"incomplete_shards": [0]},
            )
            with self.assertRaisesRegex(ValueError, "Shard status is not complete"):
                COLLECTOR.merge_shard_outputs(
                    root / "shards",
                    baseline_path=None,
                    output_catalog=root / "merged" / "data-go-kr.source-rights.v1.json",
                    output_diff=root / "merged" / "source-rights-diff.v1.json",
                    schema_path=ROOT / "schemas" / "datapan.source-rights.v1.schema.json",
                    validate=True,
                    generated_at="2026-12-26T00:00:00Z",
                    expected_shards=1,
                )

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
                return 200, json.dumps({"identifier": url.split("/")[-2], "name": "테스트 API", "license": "공공누리 제1유형"})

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
                expected_shards=2,
                output_catalog=root / "merged_ok" / "data-go-kr.source-rights.v1.json",
                output_diff=root / "merged_ok" / "source-rights-diff.v1.json",
                schema_path=ROOT / "schemas" / "datapan.source-rights.v1.schema.json",
                validate=True,
                generated_at="2026-12-23T00:00:00Z",
            )
            self.assertEqual(rc_merge_ok, 0)
            merged = root / "merged_ok" / "data-go-kr.source-rights.v1.json"
            self.assertEqual(merged.with_suffix(".json.sha256").read_text().strip(),
                             hashlib.sha256(merged.read_bytes()).hexdigest())
            self.assertFalse(list(shards_ok.rglob("*.sha256")))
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
                return 200, json.dumps({"identifier": url.split("/")[-2], "name": "테스트 API", "license": "공공누리 제1유형"})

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
            self.assertEqual(COLLECTOR.list_incomplete_shards(shards, 2), [])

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
