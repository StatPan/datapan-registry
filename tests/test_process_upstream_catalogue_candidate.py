from __future__ import annotations

import copy
import argparse
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
import sys
import urllib.error
import urllib.request
import jsonschema
from typing import Any
from datetime import datetime, timedelta, timezone
from unittest import mock


ROOT = pathlib.Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "process-upstream-catalogue-candidate.py"
# Frozen from origin/main 2cedc458; declaration tests require its historical prefix.
HISTORICAL_REGISTRY = ROOT / "tests/fixtures/link_detail_resolver/historical-registry-rows.json"
ACTUAL_COMPOSER = pathlib.Path(os.environ.get(
    "DATAPAN_TEST_COMPOSER", str(ROOT / "scripts/compose-upstream-catalogue-candidate.py"),
))
SPEC = importlib.util.spec_from_file_location("process_upstream_catalogue_candidate", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FakeResponse:
    def __init__(self, body: bytes = b"", *, content_length: str | None = None, url: str = "https://www.data.go.kr/data/2/openapi.do") -> None:
        self.body = body
        self.headers = {"Content-Length": content_length} if content_length else {}
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def geturl(self) -> str:
        return self.url

    def read(self, size: int = -1) -> bytes:
        return self.body[:size]


class FakeOpener:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response

    def open(self, request: urllib.request.Request, timeout: float):
        self.request = request
        self.timeout = timeout
        return self.response


class UpstreamCatalogueProcessorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.temp.name)
        self.baseline_path = self.root / "baseline.json"
        self.candidate_path = self.root / "candidate.registry.json"
        self.diff_path = self.root / "diff.json"
        self.evidence_path = self.root / "refresh-evidence.json"
        self.policy_path = self.root / "source-policy.json"
        self.provider_index_path = self.root / "provider-index.json"
        self.state_dir = self.root / "state"
        self.output_dir = self.root / "output"
        self.composer_path = self.root / "fixture-composer.py"
        self.now = "2026-10-01T10:00:00Z"
        self.old_link = {
            "id": "1", "provider": "data.go.kr", "type": "LINK", "title": "Existing detail",
            "operations": [{"name": "old", "endpoint": "https://api.example.gov/old", "source": {"system": "data.go.kr", "url": "https://www.data.go.kr/data/1/openapi.do", "raw": {"operation_url": "https://api.example.gov/old"}}}],
            "source": {"system": "data.go.kr", "url": "https://www.data.go.kr/data/1/openapi.do", "raw": {"type": "LINK", "api_type": "LINK", "title": "Existing detail", "guide_url": "https://www.data.go.kr/guide/1.pdf", "meta_url": "https://www.data.go.kr/data/1/openapi.do", "api_id": "1"}},
        }
        self.new_link = {
            "id": "2", "provider": "data.go.kr", "type": "LINK", "title": "New detail", "operations": [],
            "source": {"system": "data.go.kr", "url": "https://www.data.go.kr/data/2/openapi.do", "raw": {"type": "LINK", "api_type": "LINK", "title": "New detail", "meta_url": "https://www.data.go.kr/data/2/openapi.do", "api_id": "2"}},
        }

        self.baseline_path.write_text(json.dumps([self.old_link]), encoding="utf-8")
        self.candidate_path.write_text(json.dumps([self.old_link, self.new_link]), encoding="utf-8")
        self.diff_path.write_text(json.dumps({"summary": {"added": 1, "removed": 0, "changed": 0}}), encoding="utf-8")
        self.write_observation("2026-10-01T10:00:00Z")
        self.policy_path.write_text(json.dumps({"sources": [{"source_id": "data_go_kr", "canonical_registry": str(self.baseline_path)}]}), encoding="utf-8")
        self.provider_index_path.write_text(json.dumps({"adapters": [{"name": "example", "hosts": ["api.example.gov"]}]}), encoding="utf-8")
        self.composer_path.write_text(self.fake_composer_source(), encoding="utf-8")

    def pointer_only_c_root(self) -> pathlib.Path:
        """Build the production C validator inputs with the registry still an LFS pointer."""
        root = self.root / "pointer-only-c-checkout"
        root.mkdir()
        files = (
            "scripts/compose-upstream-catalogue-candidate.py",
            "scripts/generate-batch-link-detail-registry-patches.py",
            "scripts/seoul_oa109_operation_declaration.py",
            "schemas/datapan.catalogue-enrichment-evidence.v1.schema.json",
            "schemas/datapan.specs.v1.schema.json",
            "data/provider-index.json",
            "contracts/provider-operation-declarations/data-go-kr-15056854-oa-109-search-last-train-time.v1.json",
            "contracts/provider-operation-declarations/superseded/data-go-kr-15056854-oa-109-search-last-train-time.v1.json",
            "contracts/provider-operation-declarations/data-go-kr-15056854-historical-subject-0085.v1.json",
        )
        for relative in files:
            source = ROOT / relative
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        pointer = (
            b"version https://git-lfs.github.com/spec/v1\n"
            b"oid sha256:0520d0db0d9ee07b7cbccce0c08439d0b02be901bf10e8491187d96e59d7a0d0\n"
            b"size 139155499\n"
        )
        registry_pointer = root / "data/data-go-kr.registry.json"
        registry_pointer.parent.mkdir(parents=True, exist_ok=True)
        registry_pointer.write_bytes(pointer)
        self.assertLess(registry_pointer.stat().st_size, 200)
        self.assertIn(b"size 139155499\n", registry_pointer.read_bytes())
        return root

    def test_generator_revision_binds_collector_and_seoul_declaration_inputs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="collector-handoff-revision-") as temp:
            root = pathlib.Path(temp)
            scripts = root / "scripts"
            scripts.mkdir()
            processor_path = scripts / "process-upstream-catalogue-candidate.py"
            helper_path = scripts / "upstream_catalogue_handoff.py"
            expiry_path = scripts / "upstream_catalogue_expiry.py"
            shutil.copy2(ROOT / "scripts/upstream_catalogue_derivation.py", scripts / "upstream_catalogue_derivation.py")
            declaration_helper_path = scripts / "seoul_oa109_operation_declaration.py"
            snapshot_generator_path = scripts / "generate-seoul-oa109-subject-snapshot.py"
            declaration_path = root / "contracts/provider-operation-declarations/data-go-kr-15056854-oa-109-search-last-train-time.v1.json"
            historical_snapshot_path = root / "contracts/provider-operation-declarations/data-go-kr-15056854-historical-subject-0085.v1.json"
            archived = declaration_path.parent / MODULE.SEOUL_DECLARATION.SUPERSEDED_DECLARATION_PATH
            archived.parent.mkdir(parents=True)
            shutil.copy2(MODULE.SEOUL_DECLARATION.DECLARATION_PATH.parent / MODULE.SEOUL_DECLARATION.SUPERSEDED_DECLARATION_PATH, archived)
            shutil.copy2(SCRIPT, processor_path)
            shutil.copy2(ROOT / "scripts/upstream_catalogue_handoff.py", helper_path)
            shutil.copy2(ROOT / "scripts/upstream_catalogue_expiry.py", expiry_path)
            shutil.copy2(ROOT / "scripts/seoul_oa109_operation_declaration.py", declaration_helper_path)
            shutil.copy2(ROOT / "scripts/generate-seoul-oa109-subject-snapshot.py", snapshot_generator_path)
            shutil.copy2(ROOT / "contracts/provider-operation-declarations/data-go-kr-15056854-oa-109-search-last-train-time.v1.json", declaration_path)
            shutil.copy2(ROOT / "contracts/provider-operation-declarations/data-go-kr-15056854-historical-subject-0085.v1.json", historical_snapshot_path)
            shutil.copy2(ROOT / "scripts/generate-batch-link-detail-registry-patches.py", scripts / "generate-batch-link-detail-registry-patches.py")
            spec = importlib.util.spec_from_file_location("processor_revision_fixture", processor_path)
            self.assertIsNotNone(spec)
            assert spec is not None and spec.loader is not None
            processor = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(processor)

            def independently_derive() -> str:
                contract = {
                    "processor_script_sha256": hashlib.sha256(processor_path.read_bytes()).hexdigest(),
                    "collector_handoff_helper_sha256": hashlib.sha256(helper_path.read_bytes()).hexdigest(),
                    "catalogue_expiry_helper_sha256": hashlib.sha256(expiry_path.read_bytes()).hexdigest(),
                    "seoul_operation_declaration_helper_sha256": hashlib.sha256(declaration_helper_path.read_bytes()).hexdigest(),
                    "seoul_historical_subject_snapshot_generator_sha256": hashlib.sha256(snapshot_generator_path.read_bytes()).hexdigest(),
                    "seoul_operation_declaration_sha256": hashlib.sha256(declaration_path.read_bytes()).hexdigest(),
                    "seoul_historical_subject_snapshot_sha256": hashlib.sha256(historical_snapshot_path.read_bytes()).hexdigest(),
                }
                encoded = json.dumps(contract, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                return hashlib.sha256(encoded).hexdigest()

            original = processor.generator_revision()
            self.assertEqual(original, independently_derive())
            helper_path.write_bytes(helper_path.read_bytes() + b"\n# revision-bound helper change\n")
            changed = processor.generator_revision()
            self.assertNotEqual(changed, original)
            self.assertEqual(changed, independently_derive())
            revisions = (processor.generator_revision(), processor.derivation_processor_revision())
            expiry_path.write_bytes(expiry_path.read_bytes() + b"\n# expiry semantics changed\n")
            self.assertNotEqual(processor.generator_revision(), revisions[0])
            self.assertEqual(processor.generator_revision(), independently_derive())
            self.assertNotEqual(processor.derivation_processor_revision(), revisions[1])

            for path in (declaration_helper_path, snapshot_generator_path, declaration_path, historical_snapshot_path):
                previous = path.read_bytes()
                path.write_bytes(previous + b"\n# pinned declaration revision change\n")
                changed = processor.generator_revision()
                self.assertNotEqual(changed, original)
                self.assertEqual(changed, independently_derive())
                path.write_bytes(previous)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write_observation(self, observed_at: str, *, succeeded: bool = True) -> None:
        value = {
            "schema_version": "datapan.upstream-refresh-evidence.v1", "source_id": "data_go_kr",
            "observed_at": observed_at, "collection": {"attempted": True, "succeeded": succeeded},
        }
        self.evidence_path.write_text(json.dumps(value), encoding="utf-8")

    @staticmethod
    def fake_composer_source() -> str:
        return '''from __future__ import annotations
import argparse, hashlib, json, pathlib, sys
def digest(path): return hashlib.sha256(path.read_bytes()).hexdigest()
p=argparse.ArgumentParser(); p.add_argument("--baseline"); p.add_argument("--candidate"); p.add_argument("--diff"); p.add_argument("--refresh-evidence"); p.add_argument("--provider-index"); p.add_argument("--source-policy"); p.add_argument("--producer-run-id"); p.add_argument("--producer-run-url"); p.add_argument("--output-dir"); p.add_argument("--enrichment-evidence"); a=p.parse_args()
out=pathlib.Path(a.output_dir); out.mkdir(parents=True, exist_ok=True)
enrichment=json.loads(pathlib.Path(a.enrichment_evidence).read_text())
assert set(enrichment) in ({"schema_version", "original_candidate_sha256", "provider_index_sha256", "adapter_revision", "extractor_revision", "records"}, {"schema_version", "original_candidate_sha256", "provider_index_sha256", "adapter_revision", "extractor_revision", "records", "worker_outcomes"})
for row in enrichment["records"]: assert set(row) in ({"api_key", "status", "source_sha256", "guide_sha256", "observed_guide_url", "observed_guide_url_sha256", "operations", "operations_sha256", "source_provenance"}, {"api_key", "status", "source_sha256", "guide_sha256", "observed_guide_url", "observed_guide_url_sha256", "operations", "operations_sha256", "source_provenance", "declaration_provenance"})
for row in enrichment.get("worker_outcomes", []):
    assert set(row) in ({"api_key", "status", "source_sha256", "guide_sha256"}, {"api_key", "status", "source_sha256", "guide_sha256", "failure_diagnostic"}, {"api_key", "status", "source_sha256", "guide_sha256", "link_metadata"}, {"api_key", "status", "source_sha256", "guide_sha256", "failure_diagnostic", "link_metadata"})
    if "failure_diagnostic" in row:
        assert set(row["failure_diagnostic"]) in ({"code"}, {"code", "http_status"}, {"code", "phase"}, {"code", "http_status", "phase"})
(out/"composed-candidate.registry.json").write_bytes(pathlib.Path(a.candidate).read_bytes())
(out/"ready-scope.registry.json").write_bytes(pathlib.Path(a.candidate).read_bytes())
(out/"semantic-diff.json").write_text(json.dumps({"summary":{"added":1,"removed":0,"changed":0}}))
(out/"regeneration-queue.json").write_text(json.dumps({"items":[]}))
(out/"quarantine.json").write_text(json.dumps({"items":[]}))
outputs={name:digest(out/name) for name in ("composed-candidate.registry.json","ready-scope.registry.json","semantic-diff.json","regeneration-queue.json","quarantine.json")}
enriched_ids={row["api_key"]["id"] for row in enrichment["records"]}
candidate=json.loads(pathlib.Path(a.candidate).read_text())
baseline=json.loads(pathlib.Path(a.baseline).read_text())
baseline_ids={row["id"] for row in baseline}
unresolved=[{"provider":"data.go.kr","id":row["id"]} for row in candidate if row.get("type") == "LINK" and row["id"] not in enriched_ids and row["id"] not in baseline_ids]
status=__import__("os").environ.get("TEST_COMPOSER_STATUS", "no_safe_change" if unresolved else "ready_scoped")
quarantined=[] if __import__("os").environ.get("TEST_OMIT_WORKER_OUTCOMES") == "1" else unresolved
receipt={"status":status,"inputs":{"baseline_sha256":digest(pathlib.Path(a.baseline)),"candidate_sha256":digest(pathlib.Path(a.candidate))},"outputs":outputs,"scope":{"full_scope_fresh":False,"publication_allowed":False,"global_counts":{"before":1,"after":2},"applied_api_keys":[],"retained_pending_api_keys":[],"quarantined_api_keys":quarantined}}
(out/"composition-receipt.json").write_text(json.dumps(receipt))
'''

    def args(self, *, run_id: str = "101", **overrides):
        values = {
            "--baseline": self.baseline_path,
            "--candidate": self.candidate_path,
            "--diff": self.diff_path,
            "--refresh-evidence": self.evidence_path,
            "--source-policy": self.policy_path,
            "--provider-index": self.provider_index_path,
            "--state-dir": self.state_dir,
            "--output-dir": self.output_dir,
            "--checkpoint-schema": ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json",
            "--fixture-composer": self.composer_path,
            "--allow-fixture-composer": None,
            "--producer-run-id": run_id,
            "--processor-run-id": run_id,
            "--repository": "StatPan/datapan-registry",
            "--execution-mode": "fixture",
            "--producer-run-url": f"https://github.com/StatPan/datapan-registry/actions/runs/{run_id}",
            "--now": self.now,
        }
        for key, value in overrides.items():
            values[key] = value
        argv = []
        for flag, value in values.items():
            argv.append(flag)
            if value is not None:
                argv.append(str(value))
        return MODULE.build_parser().parse_args(argv)

    def authenticated_live_args(
        self, *, processor_run_id: str, processor_artifact_run_id: str,
        state_dir: pathlib.Path, output_dir: pathlib.Path, state_head_sha: str | None = None,
    ):
        producer_run_id = "37548691738"
        evidence = json.loads(self.evidence_path.read_text(encoding="utf-8"))
        snapshot = evidence.setdefault("snapshot", {})
        diff = evidence.setdefault("diff", {})
        snapshot["sha256"] = MODULE.file_sha256(self.candidate_path)
        diff["sha256"] = MODULE.file_sha256(self.diff_path)
        self.evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
        archive = self.root / "authenticated-producer-archive.zip"
        archive.write_bytes(b"authenticated fixture archive bytes")
        archive_sha = MODULE.file_sha256(archive)
        observed_dt = MODULE.parse_timestamp(evidence["observed_at"])
        iso = lambda ts: ts.isoformat().replace("+00:00", "Z")
        future_expiry = iso(
            max(observed_dt, MODULE.utc_now())
            .replace(hour=0, minute=0, second=0, microsecond=0)
            + MODULE.dt.timedelta(days=30)
        )
        envelope = {
            "schema_version": "datapan.upstream-catalogue-admission-envelope.v1",
            "repository": "StatPan/datapan-registry",
            "producer_run_id": producer_run_id,
            "run_attempt": 1,
            "head_sha": "a" * 40,
            "run_started_at": iso(observed_dt - MODULE.dt.timedelta(minutes=5)),
            "run_completed_at": iso(observed_dt),
            "observe_job_started_at": iso(observed_dt - MODULE.dt.timedelta(minutes=4)),
            "observe_job_completed_at": iso(observed_dt - MODULE.dt.timedelta(minutes=1)),
            "artifact_id": "654321",
            "artifact_name": f"upstream-catalog-refresh-{producer_run_id}",
            "artifact_expires_at": future_expiry,
            "artifact_created_at": iso(observed_dt - MODULE.dt.timedelta(minutes=2)),
            "artifact_digest_sha256": archive_sha,
            "artifact_size_bytes": archive.stat().st_size,
            "archive_sha256": archive_sha,
            "archive_size_bytes": archive.stat().st_size,
            "observed_at": evidence["observed_at"],
            "refresh_evidence_sha256": MODULE.file_sha256(self.evidence_path),
            "event": "schedule",
        }
        admission = self.root / "authenticated-producer-admission.json"
        admission.write_text(json.dumps(envelope), encoding="utf-8")
        overrides = {
            "--producer-run-id": producer_run_id,
            "--producer-run-url": f"https://github.com/StatPan/datapan-registry/actions/runs/{producer_run_id}",
            "--processor-run-id": processor_run_id,
            "--processor-artifact-run-id": processor_artifact_run_id,
            "--state-dir": state_dir,
            "--output-dir": output_dir,
            "--execution-mode": "live",
            "--artifact-name": envelope["artifact_name"],
            "--input-artifact-id": envelope["artifact_id"],
            "--artifact-expires-at": envelope["artifact_expires_at"],
            "--output-artifact-expires-at": future_expiry,
            "--producer-head-sha": envelope["head_sha"],
            "--producer-run-attempt": envelope["run_attempt"],
            "--producer-run-started-at": envelope["run_started_at"],
            "--producer-run-completed-at": envelope["run_completed_at"],
            "--producer-observe-job-started-at": envelope["observe_job_started_at"],
            "--producer-observe-job-completed-at": envelope["observe_job_completed_at"],
            "--producer-artifact-created-at": envelope["artifact_created_at"],
            "--producer-artifact-digest-sha256": envelope["artifact_digest_sha256"],
            "--producer-artifact-size-bytes": envelope["artifact_size_bytes"],
            "--producer-event": envelope["event"],
            "--collector-admission-file": admission,
            "--collector-archive": archive,
        }
        if state_head_sha is not None:
            overrides["--replay-state-head-sha"] = state_head_sha
        args = self.args(**overrides)
        args.composer = ACTUAL_COMPOSER
        args.fixture_composer = None
        args.allow_fixture_composer = False
        args.now = None
        return args

    @staticmethod
    def namespace_argv(namespace: Any) -> list[str]:
        argv: list[str] = []
        for action in MODULE.build_parser()._actions:
            if action.dest == "help" or not action.option_strings:
                continue
            value = getattr(namespace, action.dest)
            if isinstance(action, argparse._StoreTrueAction):
                if value:
                    argv.append(action.option_strings[0])
            elif value is not None:
                argv.extend((action.option_strings[0], str(value)))
        return argv

    def assert_c_processor_bundle_accepts(
        self, checkpoint: dict[str, Any], baseline: list[dict[str, Any]], candidate: list[dict[str, Any]],
        provider_index: dict[str, Any], enrichment: dict[str, Any], composer: Any,
        *, bundle_mutator: Any = None, expected_rejection: str | None = None,
        root: pathlib.Path | None = None,
        current_canonical: tuple[dict[str, Any], bytes] | None = None,
        allow_terminal_noop: bool = False,
    ) -> pathlib.Path:
        """Exercise the real C bundle gate over a real composition result."""
        import importlib.util

        validation_root = root or ROOT

        runner_spec = importlib.util.spec_from_file_location(
            "seoul_test_canonical_promotion", ROOT / "scripts/run-canonical-update-promotion.py",
        )
        assert runner_spec is not None and runner_spec.loader is not None
        runner = importlib.util.module_from_spec(runner_spec)
        runner_spec.loader.exec_module(runner)
        baseline_sha = MODULE.file_sha256(self.baseline_path)
        candidate_sha = MODULE.file_sha256(self.candidate_path)
        provider_sha = MODULE.file_sha256(self.provider_index_path)
        registry_schema = composer.load_json(composer.REGISTRY_SCHEMA)
        result = composer.compose_registries(
            baseline, candidate, provider_index,
            baseline_sha256=baseline_sha,
            candidate_sha256=candidate_sha,
            provider_index_sha256=provider_sha,
            enrichment_evidence=enrichment,
            registry_schema=registry_schema,
        )
        expected_status = checkpoint.get("outcome", {}).get("composer_status")
        self.assertEqual(result["status"], expected_status)
        input_paths = {
            "baseline": self.baseline_path,
            "candidate": self.candidate_path,
            "full_diff": self.diff_path,
            "refresh_evidence": self.evidence_path,
            "provider_index": self.provider_index_path,
            "source_policy": self.policy_path,
            "registry_schema": composer.REGISTRY_SCHEMA,
            "provider_index_schema": ROOT / "schemas/datapan.provider-index.v1.schema.json",
            "diff_schema": ROOT / "schemas/datapan.catalog-diff.v1.schema.json",
            "refresh_evidence_schema": ROOT / "schemas/datapan.upstream-refresh-evidence.v1.schema.json",
            "enrichment_evidence_schema": ROOT / "schemas/datapan.catalogue-enrichment-evidence.v1.schema.json",
            "composer": ROOT / "scripts/compose-upstream-catalogue-candidate.py",
            "receipt_schema": composer.RECEIPT_SCHEMA,
        }
        input_digests = {
            name: {"bytes": path.stat().st_size, "sha256": MODULE.file_sha256(path)}
            for name, path in input_paths.items()
        }
        payloads = composer.build_bundle(
            result,
            input_digests=input_digests,
            run_id="20100000000",
            run_url="https://github.com/StatPan/datapan-registry/actions/runs/20100000000",
        )
        bundle_index = len(list(self.root.glob("c-processor-bundle-*")))
        bundle_dir = self.root / f"c-processor-bundle-{checkpoint['generation_id'][:8]}-{bundle_index}"
        bundle_dir.mkdir()
        for name, payload in payloads.items():
            (bundle_dir / name).write_bytes(payload)
        (bundle_dir / "upstream-catalogue-enrichment-evidence.json").write_bytes(
            MODULE.canonical_json(enrichment) + b"\n",
        )
        if bundle_mutator is not None:
            bundle_mutator(bundle_dir)
            composition_path = bundle_dir / "composition-receipt.json"
            composition_receipt = json.loads(composition_path.read_text(encoding="utf-8"))
            for name in composition_receipt.get("outputs", {}):
                path = bundle_dir / name
                composition_receipt["outputs"][name] = {
                    "bytes": path.stat().st_size,
                    "sha256": MODULE.file_sha256(path),
                }
            composition_path.write_bytes(MODULE.canonical_json(composition_receipt) + b"\n")

        final = copy.deepcopy(checkpoint)
        processor_run_id = str(final["output_artifact"]["name"]).removeprefix("upstream-catalogue-processing-")
        processor_artifact_run_id = str(final["output_artifact"]["run_id"])
        final["output_artifact"].update({
            "artifact_id": "20100000001",
            "expires_at": "2026-11-01T00:00:00Z",
            "name": f"upstream-catalogue-processing-{processor_run_id}",
            "run_id": processor_artifact_run_id,
        })
        final["output_digests"] = []
        for name in runner.REQUIRED_PROCESSOR_FILES:
            if name == "upstream-catalogue-processing-result.json":
                result_receipt = MODULE.processing_result(
                    final,
                    producer_run_id=str(final["last_observation"]["producer_run_id"]),
                    processor_run_id=processor_run_id,
                    processor_artifact_run_id=processor_artifact_run_id,
                )
                (bundle_dir / name).write_bytes(MODULE.canonical_json(result_receipt) + b"\n")
            final["output_digests"].append({
                "path": name,
                "sha256": MODULE.file_sha256(bundle_dir / name),
                "bytes": (bundle_dir / name).stat().st_size,
            })
        final["output_artifact"]["bundle_manifest_sha256"] = MODULE.sha256_bytes(
            MODULE.canonical_json(final["output_digests"]),
        )
        final["last_heartbeat_at"] = max(
            str(final["last_heartbeat_at"]), "2026-10-05T00:00:00Z",
        )
        uploaded = copy.deepcopy(final)
        uploaded["output_artifact"]["artifact_id"] = None
        uploaded["output_artifact"]["expires_at"] = "2026-10-31T00:00:00Z"
        (bundle_dir / "upstream-catalogue-checkpoint-receipt.json").write_bytes(
            MODULE.canonical_json(MODULE.seal_checkpoint(uploaded)) + b"\n",
        )
        schema = json.loads((ROOT / "schemas/datapan.catalogue-composition-receipt.v1.schema.json").read_text())
        composition_helper = runner.load_canonical_update_pr(ROOT)
        canonical_context = None
        if current_canonical is not None:
            identity, canonical_bytes = current_canonical
            canonical_path = (
                validation_root / ".datapan/current-canonical"
                / pathlib.Path(*pathlib.PurePosixPath(identity["registry_path"]).parts)
            )
            canonical_path.parent.mkdir(parents=True, exist_ok=True)
            canonical_path.write_bytes(canonical_bytes)
            canonical_context = {"identity": identity, "rows": json.loads(canonical_bytes)}
        if expected_rejection is None:
            validate = lambda: runner.validate_processor_bundle(
                final, bundle_dir, schema, composition_helper, root=validation_root,
                canonical_context=canonical_context,
                allow_terminal_noop=allow_terminal_noop,
            )
            validate()
        else:
            with self.assertRaisesRegex(runner.PromotionError, expected_rejection):
                validate = lambda: runner.validate_processor_bundle(
                    final, bundle_dir, schema, composition_helper, root=validation_root,
                    canonical_context=canonical_context,
                    allow_terminal_noop=allow_terminal_noop,
                )
                validate()
        return bundle_dir

    def successful_fetch(self, url: str, timeout: float) -> str:
        self.assertRegex(url, r"^https://www\.data\.go\.kr/data/[0-9]+/openapi\.do$")
        self.assertLessEqual(timeout, 30)
        return '<a href="https://api.example.gov/detail" onclick="fn_LinkApiRequest()">API</a>'

    def test_current_template_resolves_metadata_without_inventing_operation(self) -> None:
        page_url = "https://www.data.go.kr/data/2/openapi.do"
        page_bytes = (
            '<button type="button" onclick="fn_goUrlLink(\'2\')">Open</button>'
            '<input type="hidden" id="publicDataPk" value="2">'
            '<input type="hidden" id="publicDataDetailPk" value="uddi:fixture-2">'
        ).encode("utf-8")
        resolver_bytes = json.dumps({
            "publicDataDetailPk": "uddi:fixture-2",
            "linkUrl": "http://api.example.gov/catalogue/landing",
            "status": True,
        }, separators=(",", ":")).encode("utf-8")
        page_calls: list[str] = []
        resolver_calls: list[str] = []

        def page_fetch(url: str, _timeout: float):
            page_calls.append(url)
            return MODULE.DetailPageObservation(
                body=page_bytes.decode("utf-8"), page_url=url, effective_url=url,
                page_sha256=MODULE.sha256_bytes(page_bytes), observed_at=self.now, page_bytes=page_bytes,
            )

        def resolver_fetch(url: str, _timeout: float):
            resolver_calls.append(url)
            return MODULE.LinkResolverObservation(
                body=resolver_bytes, request_url=url, effective_url=url, observed_at=self.now,
            )

        self.provider_index_path.write_text(json.dumps({
            "adapters": [{"name": "example", "hosts": ["api.example.gov"]}],
        }), encoding="utf-8")
        code, checkpoint = MODULE.process(
            self.args(), fetcher=page_fetch, resolver_fetcher=resolver_fetch, sleeper=lambda _delay: None,
        )
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual(code, 2)
        self.assertEqual(page_calls, [page_url])
        self.assertEqual(resolver_calls, ["https://www.data.go.kr/tcs/dss/selectApiLinkUrl.do?publicDataPk=2"])
        self.assertEqual(evidence["records"], [])
        outcome = evidence["worker_outcomes"][0]
        self.assertEqual(outcome["status"], "quarantined")
        self.assertEqual(outcome["failure_diagnostic"], {
            "code": "resolved_link_operation_contract_unproven",
            "phase": "resolver",
            "contract_failure": MODULE.contract_failure_value("no_reviewed_declaration"),
        })

    def test_seoul_oa109_declaration_flows_through_worker_resume_and_composer(self) -> None:
        import importlib.util

        subject = json.loads(HISTORICAL_REGISTRY.read_text(encoding="utf-8"))
        subject = next(row for row in subject if row["id"] == "15056854")
        # This is a newly seen source row, so use an empty baseline: the
        # processor deliberately spends no HTTP detail budget for an unchanged
        # existing source row without a stale cached observation.
        baseline: list[dict[str, Any]] = []
        candidate = copy.deepcopy(subject)
        self.write_real_composer_inputs(baseline, [candidate], self.now)
        self.provider_index_path.write_bytes((ROOT / "data/provider-index.json").read_bytes())

        helper = MODULE.SEOUL_DECLARATION
        source_pin = helper.validate_committed_prefix_snapshot(ROOT)
        self.assertEqual(source_pin["commit"], "0085b357289755d6b3fb60a7259bd85da42d2962")
        self.assertEqual(source_pin["source_manifest_sha256"], "89afa12758dd3eded5ce5a96275572a8826574d4e7ead020412f7a76d6bb60ba")
        self.assertEqual(source_pin["source_file_git_blob_sha1"], "fcd4a814348b7beff832737402b5ec22642d4228")
        self.assertTrue(source_pin["materialized_registry_verified"])
        detail_id = subject["source"]["raw"]["id"]
        page_url = helper.PAGE_URL
        page_body = (
            f'<button type="button" onclick="fn_goUrlLink(\'15056854\')">Open</button>'
            '<input type="hidden" id="publicDataPk" value="15056854">'
            f'<input type="hidden" id="publicDataDetailPk" value="{detail_id}">'
        ).encode("utf-8")
        resolver_body = json.dumps({
            "publicDataDetailPk": detail_id,
            "linkUrl": helper.DECLARATION["subject"]["source_metadata_target"],
            "status": True,
        }, separators=(",", ":")).encode("utf-8")

        def fetch_page(url: str, _timeout: float):
            self.assertEqual(url, page_url)
            return MODULE.DetailPageObservation(
                body=page_body.decode("utf-8"), page_url=page_url, effective_url=page_url,
                page_sha256=MODULE.sha256_bytes(page_body), observed_at=self.now, page_bytes=page_body,
            )

        def fetch_resolver(url: str, _timeout: float):
            self.assertEqual(url, helper.RESOLVER_URL)
            return MODULE.LinkResolverObservation(
                body=resolver_body, request_url=url, effective_url=url, observed_at=self.now,
            )

        actual_composer = ROOT / "scripts/compose-upstream-catalogue-candidate.py"
        process_args = self.args(run_id="101001", **{
            "--composer": ACTUAL_COMPOSER,
        })
        process_args.fixture_composer = None
        process_args.allow_fixture_composer = False
        code, checkpoint = MODULE.process(
            process_args,
            fetcher=fetch_page,
            resolver_fetcher=fetch_resolver,
            sleeper=lambda _delay: None,
        )
        self.assertEqual(code, 0, checkpoint)
        evidence_path = self.output_dir / "upstream-catalogue-enrichment-evidence.json"
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        self.assertEqual(len(evidence["records"]), 1)
        record = evidence["records"][0]
        self.assertEqual(
            record["declaration_provenance"]["historical_operation_prefix"]["canonical_operations_sha256"],
            "a22776819f63f30f9294f21dcacfd2447577e700425c02fb25e0e5e2c5f05def",
        )
        self.assertEqual(
            record["declaration_provenance"]["source_review_record"]["review_decision_recorded_at"],
            "2026-10-05T03:14:39Z",
        )
        self.assertEqual(len(record["operations"]), 2)
        self.assertEqual(record["operations"][:1], subject["operations"][:1])
        declared = record["operations"][-1]
        self.assertEqual(declared["http_method"], "GET")
        self.assertEqual(declared["method_evidence"], "target-service-hyperlink-navigation-v1")
        self.assertEqual(len(declared["request_params"]), 8)
        self.assertEqual(len(declared["response_params"]), 8)
        self.assertFalse(record["declaration_provenance"]["method_derivation"]["execution_verified"])
        self.assertFalse(record["declaration_provenance"]["method_derivation"]["exclusive_method_claim"])

        schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text())
        registered = __import__("json").loads((ROOT / "data/provider-index.json").read_text())
        resumed = MODULE.validated_resume_records(
            evidence_path,
            checkpoint=checkpoint,
            state_dir=self.state_dir,
            source_id="data_go_kr",
            checkpoint_schema=schema,
            provider_index_sha256=MODULE.file_sha256(self.provider_index_path),
            candidate_by_id={candidate["id"]: candidate},
            registered_hosts=MODULE.DETAIL_HELPERS.registered_hosts(registered),
            now=MODULE.parse_timestamp(self.now),
        )
        self.assertEqual(resumed["15056854"]["declaration_provenance"], record["declaration_provenance"])

        composer_spec = importlib.util.spec_from_file_location("seoul_test_composer", actual_composer)
        assert composer_spec is not None and composer_spec.loader is not None
        composer = importlib.util.module_from_spec(composer_spec)
        composer_spec.loader.exec_module(composer)
        provider_index = json.loads(self.provider_index_path.read_text(encoding="utf-8"))
        diagnostic_evidence_row = composer.apply_enrichment_record(candidate, record)
        composer.SEOUL_OPERATION_DECLARATION.validate_enriched_record(candidate, record)
        composer.SEOUL_OPERATION_DECLARATION.validate_declared_operation(candidate, declared)
        composer.LINK_DETAIL_HELPERS.validate_link_metadata(
            record["declaration_provenance"]["page_resolver"],
            candidate["id"],
            composer.registered_hosts(provider_index),
        )
        validated_enrichment = composer.validate_enrichment_evidence(
            evidence,
            candidate_by_key={("data.go.kr", candidate["id"]): candidate},
            baseline_by_key={},
            candidate_sha256=MODULE.file_sha256(self.candidate_path),
            provider_index_sha256=MODULE.file_sha256(self.provider_index_path),
            hosts=composer.registered_hosts(provider_index),
            registry_schema=composer.load_json(composer.REGISTRY_SCHEMA),
        )
        self.assertNotIn("_binding_error", validated_enrichment[("data.go.kr", candidate["id"])])
        changed_observation = copy.deepcopy(evidence)
        changed_record = changed_observation["records"][0]
        changed_record["observed_guide_url"] = "https://untrusted.example/guide.pdf"
        changed_record["observed_guide_url_sha256"] = MODULE.sha256_bytes(
            changed_record["observed_guide_url"].encode("utf-8"),
        )
        rejected_observation = composer.validate_enrichment_evidence(
            changed_observation,
            candidate_by_key={("data.go.kr", candidate["id"]): candidate},
            baseline_by_key={},
            candidate_sha256=MODULE.file_sha256(self.candidate_path),
            provider_index_sha256=MODULE.file_sha256(self.provider_index_path),
            hosts=composer.registered_hosts(provider_index),
            registry_schema=composer.load_json(composer.REGISTRY_SCHEMA),
        )
        self.assertIn("_binding_error", rejected_observation[("data.go.kr", candidate["id"])])

        changed_source = copy.deepcopy(candidate)
        changed_source["source"]["raw"]["guide_url"] = "https://untrusted.example/changed-source-guide.pdf"
        rejected_source = composer.validate_enrichment_evidence(
            evidence,
            candidate_by_key={("data.go.kr", changed_source["id"]): changed_source},
            baseline_by_key={},
            candidate_sha256=MODULE.file_sha256(self.candidate_path),
            provider_index_sha256=MODULE.file_sha256(self.provider_index_path),
            hosts=composer.registered_hosts(provider_index),
            registry_schema=composer.load_json(composer.REGISTRY_SCHEMA),
        )
        self.assertIn("_binding_error", rejected_source[("data.go.kr", candidate["id"])])
        composed = composer.compose_registries(
            baseline, [candidate], provider_index,
            baseline_sha256=MODULE.file_sha256(self.baseline_path),
            candidate_sha256=MODULE.file_sha256(self.candidate_path),
            provider_index_sha256=MODULE.file_sha256(self.provider_index_path),
            enrichment_evidence=evidence,
        )
        composed_row = composed["composed_registry"][0]
        self.assertEqual(composed_row["operations"][:1], subject["operations"][:1])
        self.assertEqual(len(composed_row["operations"]), 2, composed["semantic_diff"]["api_decisions"])
        self.assertEqual(composed_row["operations"][1], declared)
        self.assertEqual(composer.operation_counts([composed_row])["gateway"], 1)

        def metadata_owner(identity: str, op: dict[str, Any]) -> dict[str, Any]:
            owner = copy.deepcopy(subject)
            owner["id"] = identity
            owner["operations"] = [copy.deepcopy(op)]
            source_url = f"https://www.data.go.kr/catalog/{identity}/openapi.json"
            for row in (owner, *owner["operations"]):
                row["source"]["url"] = source_url
                row["source"]["raw"].update({
                    "list_id": identity,
                    "meta_url": source_url,
                    "id": f"uddi:test-{identity}",
                    "guide_url": "https://data.seoul.go.kr/guide.pdf",
                })
            return owner

        oa101 = metadata_owner("15057982", subject["operations"][1])
        oa108 = metadata_owner("15058970", subject["operations"][2])
        foreign = metadata_owner("99999999", subject["operations"][1])
        unreviewed = copy.deepcopy(subject["operations"][1])
        unreviewed["endpoint"] = unreviewed["source"]["raw"]["operation_url"] = (
            helper.reviewed_seoul_target("OA-999")
        )
        foreign_prior = metadata_owner(foreign["id"], unreviewed)
        unrelated = metadata_owner("99999998", unreviewed)
        wrong_owner = metadata_owner(oa101["id"], subject["operations"][2])
        duplicate = copy.deepcopy(oa101)
        duplicate["operations"].append(copy.deepcopy(duplicate["operations"][0]))

        def compose_migration(
            prior: list[dict[str, Any]], observation: list[dict[str, Any]],
        ) -> dict[str, Any]:
            candidate_sha256 = MODULE.sha256_bytes(MODULE.canonical_json(observation))
            return composer.compose_registries(
                prior, observation, provider_index,
                baseline_sha256=MODULE.sha256_bytes(MODULE.canonical_json(prior)),
                candidate_sha256=candidate_sha256,
                provider_index_sha256=MODULE.file_sha256(self.provider_index_path),
                enrichment_evidence={**evidence, "original_candidate_sha256": candidate_sha256},
            )

        migrated = compose_migration([subject, oa101, oa108], [candidate])
        self.assertEqual(migrated["composed_registry"], [composed_row, oa101, oa108])
        self.assertEqual(migrated["ready_scope_registry"], [composed_row])
        self.assertEqual(migrated["semantic_diff"]["api_decisions"][0]["disposition"], "accept_changed")
        for name, prior, observation, quarantined, ready in (
            ("one-row", [subject], [candidate], {}, []),
            ("missing-in-input", [subject, oa101], [candidate, oa108], {}, [oa108]),
            ("duplicate-in-input", [subject, duplicate, oa108], [candidate], {}, []),
            ("foreign-in-input", [subject, oa101, oa108, foreign], [candidate], {}, []),
            ("foreign-new", [subject, oa101, oa108], [candidate, foreign, unrelated],
             {foreign["id"]: "candidate_excluded"}, [unrelated]),
            ("foreign-changed", [subject, oa101, oa108, foreign_prior], [candidate, foreign],
             {foreign["id"]: "baseline_retained"}, []),
            ("wrong-owner", [subject, oa101, oa108], [candidate, wrong_owner],
             {oa101["id"]: "baseline_retained"}, []),
            ("duplicate-owner", [subject, oa101, oa108], [candidate, duplicate],
             {oa101["id"]: "baseline_retained"}, []),
            ("wrong-new-owner", [subject, oa108], [candidate, wrong_owner],
             {oa101["id"]: "candidate_excluded"}, []),
        ):
            with self.subTest(owner_inventory=name):
                held = compose_migration(prior, observation)
                self.assertEqual(held["composed_registry"], [*prior, *ready])
                self.assertEqual(held["ready_scope_registry"], ready)
                self.assertEqual({item["api_key"]["id"]: item["record_state"]
                                  for item in held["quarantine"]["items"]},
                                 {subject["id"]: "baseline_retained", **quarantined})
                decision = held["semantic_diff"]["api_decisions"][0]
                self.assertEqual(decision["disposition"], "quarantine")
                self.assertEqual(decision["findings"], ["reviewed_seoul_owner_set_mismatch"])
                self.assertEqual(held["quarantine"]["items"][0]["record_state"], "baseline_retained")
                self.assertEqual(held["regeneration_queue"]["items"][0]["required_evidence"],
                                 ["reviewed_seoul_owner_inventory"])
        self.assertTrue(composer.reviewed_oa109_transition(subject, composed_row))
        superseded = copy.deepcopy(composed_row)
        superseded["operations"][1:1] = copy.deepcopy(subject["operations"][1:])
        superseded["operations"][-1]["source"]["raw"]["operation_declaration_sha256"] = (
            helper.SUPERSEDED_DECLARATION_SHA256
        )
        self.assertEqual(helper.migrate_superseded_subject_row(superseded), composed_row)
        self.assertTrue(composer.reviewed_oa109_transition(superseded, composed_row))
        migrated = compose_migration([superseded, oa101, oa108], [candidate])
        self.assertEqual(migrated["composed_registry"], [composed_row, oa101, oa108])
        self.assertEqual(migrated["ready_scope_registry"], [composed_row])
        held = compose_migration([superseded], [candidate])
        self.assertEqual(held["composed_registry"], [superseded])
        self.assertEqual(held["ready_scope_registry"], [])
        forged = copy.deepcopy(composed_row)
        forged["operations"].insert(1, copy.deepcopy(subject["operations"][1]))
        self.assertFalse(composer.reviewed_oa109_transition(subject, forged))
        stale_operation = copy.deepcopy(composed_row)
        stale_operation["operations"][-1]["source"]["raw"]["operation_declaration_sha256"] = (
            helper.SUPERSEDED_DECLARATION_SHA256
        )
        with self.assertRaises(helper.DeclarationError):
            helper.validate_stored_subject_row(stale_operation)
        self.assert_c_processor_bundle_accepts(
            checkpoint, baseline, [candidate], provider_index, evidence, composer,
        )

        def write_json(path: pathlib.Path, value: Any) -> None:
            path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")

        def mutate_provenance_digest(bundle_dir: pathlib.Path) -> None:
            path = bundle_dir / "upstream-catalogue-enrichment-evidence.json"
            value = json.loads(path.read_text(encoding="utf-8"))
            value["records"][0]["declaration_provenance"]["declaration_sha256"] = "0" * 64
            write_json(path, value)

        def mutate_review_clock(bundle_dir: pathlib.Path) -> None:
            path = bundle_dir / "upstream-catalogue-enrichment-evidence.json"
            value = json.loads(path.read_text(encoding="utf-8"))
            value["records"][0]["declaration_provenance"]["source_review_record"]["review_decision_recorded_at"] = "2026-10-05T03:14:40Z"
            write_json(path, value)

        def mutate_prefix_digest(bundle_dir: pathlib.Path) -> None:
            path = bundle_dir / "upstream-catalogue-enrichment-evidence.json"
            value = json.loads(path.read_text(encoding="utf-8"))
            value["records"][0]["declaration_provenance"]["historical_operation_prefix"]["canonical_operations_sha256"] = "0" * 64
            write_json(path, value)

        def mutate_prefix_name(bundle_dir: pathlib.Path) -> None:
            evidence_path = bundle_dir / "upstream-catalogue-enrichment-evidence.json"
            evidence_value = json.loads(evidence_path.read_text(encoding="utf-8"))
            evidence_record = evidence_value["records"][0]
            evidence_record["operations"][0]["name"] += " forged-prefix"
            evidence_record["operations_sha256"] = composer.operations_digest(evidence_record["operations"])
            write_json(evidence_path, evidence_value)
            for name in ("composed-candidate.registry.json", "ready-scope.registry.json"):
                path = bundle_dir / name
                rows = json.loads(path.read_text(encoding="utf-8"))
                target = next(row for row in rows if row.get("id") == "15056854")
                target["operations"][0]["name"] += " forged-prefix"
                write_json(path, rows)

        def mutate_source_origin(bundle_dir: pathlib.Path) -> None:
            for name in ("composed-candidate.registry.json", "ready-scope.registry.json"):
                path = bundle_dir / name
                rows = json.loads(path.read_text(encoding="utf-8"))
                target = next(row for row in rows if row.get("id") == "15056854")
                target["source"]["url"] = "https://attacker.invalid/catalog/15056854"
                write_json(path, rows)

        def mutate_strip_declaration_marker(bundle_dir: pathlib.Path) -> None:
            path = bundle_dir / "upstream-catalogue-enrichment-evidence.json"
            value = json.loads(path.read_text(encoding="utf-8"))
            value["records"][0].pop("declaration_provenance")
            write_json(path, value)

        def mutate_composed_counterpart_only(bundle_dir: pathlib.Path) -> None:
            path = bundle_dir / "composed-candidate.registry.json"
            rows = json.loads(path.read_text(encoding="utf-8"))
            target = next(row for row in rows if row.get("id") == "15056854")
            target["operations"][-1]["name"] += " counterpart-only tampering"
            write_json(path, rows)

        def mutate_ready_counterpart_only(bundle_dir: pathlib.Path) -> None:
            path = bundle_dir / "ready-scope.registry.json"
            rows = json.loads(path.read_text(encoding="utf-8"))
            target = next(row for row in rows if row.get("id") == "15056854")
            target["operations"][-1]["name"] += " counterpart-only tampering"
            write_json(path, rows)

        def mutate_final_prefix(
            bundle_dir: pathlib.Path, *, targets: tuple[str, ...], kind: str,
        ) -> None:
            for filename in targets:
                path = bundle_dir / filename
                rows = json.loads(path.read_text(encoding="utf-8"))
                target = next(row for row in rows if row.get("id") == "15056854")
                operations = target["operations"]
                if kind == "request":
                    operations[0]["request_params"] = [{"name": "FORGED", "type": "string", "required": True}]
                elif kind == "delete":
                    operations.pop(0)
                elif kind == "duplicate":
                    operations.insert(0, copy.deepcopy(operations[0]))
                elif kind == "source_url":
                    target["source"]["url"] = "https://attacker.invalid/catalogue"
                elif kind == "uddi":
                    target["source"]["raw"]["id"] = "uddi:forged"
                else:
                    raise AssertionError(f"unknown final prefix mutation: {kind}")
                write_json(path, rows)

        for mutation in (
            mutate_provenance_digest,
            mutate_review_clock,
            mutate_prefix_digest,
            mutate_prefix_name,
            mutate_source_origin,
            mutate_strip_declaration_marker,
            mutate_composed_counterpart_only,
            mutate_ready_counterpart_only,
        ):
            self.assert_c_processor_bundle_accepts(
                checkpoint, baseline, [candidate], provider_index, evidence, composer,
                bundle_mutator=mutation,
                expected_rejection="processor .* declaration|historical prefix authority",
            )

        for target_files, kind in (
            (("composed-candidate.registry.json",), "request"),
            (("composed-candidate.registry.json",), "delete"),
            (("composed-candidate.registry.json",), "duplicate"),
            (("ready-scope.registry.json",), "request"),
            (("ready-scope.registry.json",), "delete"),
            (("ready-scope.registry.json",), "duplicate"),
            (("composed-candidate.registry.json", "ready-scope.registry.json"), "request"),
            (("ready-scope.registry.json",), "source_url"),
            (("ready-scope.registry.json",), "uddi"),
        ):
            self.assert_c_processor_bundle_accepts(
                checkpoint, baseline, [candidate], provider_index, evidence, composer,
                bundle_mutator=lambda bundle_dir, target_files=target_files, kind=kind: mutate_final_prefix(
                    bundle_dir, targets=target_files, kind=kind,
                ),
                expected_rejection="processor .* (full Seoul subject|declaration)",
            )

        def mutate_declared_operation(field_path: tuple[str, ...], value: Any) -> Any:
            def set_field(operation: dict[str, Any]) -> None:
                target = operation
                for component in field_path[:-1]:
                    target = target[component]
                target[field_path[-1]] = value

            def mutate(bundle_dir: pathlib.Path) -> None:
                for name in (
                    "upstream-catalogue-enrichment-evidence.json",
                    "composed-candidate.registry.json",
                    "ready-scope.registry.json",
                ):
                    path = bundle_dir / name
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    if name == "upstream-catalogue-enrichment-evidence.json":
                        operation = payload["records"][0]["operations"][-1]
                        set_field(operation)
                        payload["records"][0]["operations_sha256"] = composer.operations_digest(
                            payload["records"][0]["operations"],
                        )
                        payload["records"][0]["declaration_provenance"]["operation_sha256"] = (
                            composer.SEOUL_OPERATION_DECLARATION.digest_json(operation)
                        )
                    else:
                        target = next(row for row in payload if row.get("id") == "15056854")
                        set_field(target["operations"][-1])
                    write_json(path, payload)
            return mutate

        def mutate_declared_source_url(bundle_dir: pathlib.Path) -> None:
            for name in (
                "upstream-catalogue-enrichment-evidence.json",
                "composed-candidate.registry.json",
                "ready-scope.registry.json",
            ):
                path = bundle_dir / name
                payload = json.loads(path.read_text(encoding="utf-8"))
                if name == "upstream-catalogue-enrichment-evidence.json":
                    operation = payload["records"][0]["operations"][-1]
                    operation["source"]["url"] = "https://attacker.invalid/openapi"
                    payload["records"][0]["operations_sha256"] = composer.operations_digest(
                        payload["records"][0]["operations"],
                    )
                    payload["records"][0]["declaration_provenance"]["operation_sha256"] = (
                        composer.SEOUL_OPERATION_DECLARATION.digest_json(operation)
                    )
                else:
                    target = next(row for row in payload if row.get("id") == "15056854")
                    target["operations"][-1]["source"]["url"] = "https://attacker.invalid/openapi"
                write_json(path, payload)

        for mutation in (
            mutate_declared_operation(("http_method",), "POST"),
            mutate_declared_operation(("source", "raw", "provider_dataset_id"), "OA-101"),
            mutate_declared_source_url,
        ):
            self.assert_c_processor_bundle_accepts(
                checkpoint, baseline, [candidate], provider_index, evidence, composer,
                bundle_mutator=mutation,
                expected_rejection="processor .* declaration|historical prefix authority",
            )

        other_api = copy.deepcopy(candidate)
        other_api["id"] = "2"
        other_api["source"]["url"] = "https://www.data.go.kr/catalog/2/openapi.json"
        other_api["source"]["raw"]["id"] = "uddi:fixture-2"
        other_api["source"]["raw"]["list_id"] = "2"
        other_operation = copy.deepcopy(subject["operations"][0])
        other_operation["source"]["url"] = other_api["source"]["url"]
        other_errors = composer.operation_provenance_errors(
            other_api,
            other_operation,
            composer.registered_hosts(provider_index),
            source_page_url="https://www.data.go.kr/data/2/openapi.do",
        )
        self.assertIn("operation_source_url_differs_from_api", other_errors)

        manifest_spec = importlib.util.spec_from_file_location(
            "seoul_test_operation_manifest", ROOT / "scripts/generate-data-go-kr-operation-manifest.py",
        )
        assert manifest_spec is not None and manifest_spec.loader is not None
        manifest_generator = importlib.util.module_from_spec(manifest_spec)
        manifest_spec.loader.exec_module(manifest_generator)
        prior_registry_path = manifest_generator.REGISTRY
        try:
            manifest_generator.REGISTRY = self.candidate_path
            operation_manifest = manifest_generator.build([composed_row])
        finally:
            manifest_generator.REGISTRY = prior_registry_path
        manifest_schema = json.loads((ROOT / "schemas/datapan.data-go-kr-operation-manifest.v1.schema.json").read_text())
        __import__("jsonschema").Draft202012Validator(
            manifest_schema, format_checker=__import__("jsonschema").FormatChecker(),
        ).validate(operation_manifest)
        manifest_entry = next(
            item for item in operation_manifest["operations"]
            if item["provenance"]["upstream_operation_key"] == helper.OPERATION_KEY
        )
        self.assertEqual(manifest_entry["transport"]["method"], "GET")
        self.assertEqual(manifest_entry["transport"]["method_evidence"], "target-service-hyperlink-navigation-v1")
        self.assertEqual(manifest_entry["requirements"]["auth_parameter_names"], ["KEY"])
        self.assertEqual(len(manifest_entry["requirements"]["all_request_parameters"]), 8)

        projection_spec = importlib.util.spec_from_file_location(
            "seoul_test_runtime_projection", ROOT / "scripts/runtime_evidence_projection.py",
        )
        assert projection_spec is not None and projection_spec.loader is not None
        projection = importlib.util.module_from_spec(projection_spec)
        projection_spec.loader.exec_module(projection)
        runtime_contract = projection.operation_contract(composed_row, declared, 3, manifest_entry)
        self.assertTrue(runtime_contract["contract_complete"], runtime_contract["incomplete_reasons"])
        self.assertEqual(runtime_contract["upstream_operation_key"], helper.OPERATION_KEY)

    def test_seoul_operationless_baseline_preserves_active_link_in_real_composer_and_c(self) -> None:
        import importlib.util

        subject = json.loads(HISTORICAL_REGISTRY.read_text(encoding="utf-8"))
        candidate = next(row for row in subject if row["id"] == "15056854")
        self.write_real_composer_inputs([], [candidate], self.now)
        self.provider_index_path.write_bytes((ROOT / "data/provider-index.json").read_bytes())
        helper = MODULE.SEOUL_DECLARATION
        detail_id = candidate["source"]["raw"]["id"]
        page_body = (
            "<button type=\"button\" onclick=\"fn_goUrlLink('15056854')\">Open</button>"
            "<input type=\"hidden\" id=\"publicDataPk\" value=\"15056854\">"
            f"<input type=\"hidden\" id=\"publicDataDetailPk\" value=\"{detail_id}\">"
        ).encode("utf-8")
        resolver_body = json.dumps({
            "publicDataDetailPk": detail_id,
            "linkUrl": helper.DECLARATION["subject"]["source_metadata_target"],
            "status": True,
        }, separators=(",", ":")).encode("utf-8")
        page_calls: list[str] = []
        resolver_calls: list[str] = []

        def page_fetch(url: str, _timeout: float):
            self.assertEqual(url, helper.PAGE_URL)
            page_calls.append(url)
            return MODULE.DetailPageObservation(
                body=page_body.decode("utf-8"), page_url=url, effective_url=url,
                page_sha256=MODULE.sha256_bytes(page_body), observed_at=self.now, page_bytes=page_body,
            )

        def resolver_fetch(url: str, _timeout: float):
            self.assertEqual(url, helper.RESOLVER_URL)
            resolver_calls.append(url)
            return MODULE.LinkResolverObservation(
                body=resolver_body, request_url=url, effective_url=url, observed_at=self.now,
            )

        first_args = self.args(run_id="101001", **{
            "--composer": ACTUAL_COMPOSER,
        })
        first_args.fixture_composer = None
        first_args.allow_fixture_composer = False
        first_code, first_checkpoint = MODULE.process(
            first_args, fetcher=page_fetch, resolver_fetcher=resolver_fetch, sleeper=lambda _delay: None,
        )
        self.assertEqual(first_code, 0, first_checkpoint)
        self.assertEqual(first_checkpoint["status"], "ready")
        self.assertEqual(len(page_calls), 1)
        self.assertEqual(len(resolver_calls), 1)
        cached_dir = self.root / "cached-seoul"
        cached_dir.mkdir()
        cached_evidence_path = cached_dir / "upstream-catalogue-enrichment-evidence.json"
        cached_evidence_path.write_bytes(
            (self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_bytes(),
        )

        baseline = copy.deepcopy(candidate)
        baseline["operations"] = []
        self.write_real_composer_inputs([baseline], [candidate], self.now)
        second_args = self.args(run_id="101002", **{
            "--composer": ACTUAL_COMPOSER,
            "--resume-enrichment-evidence": cached_evidence_path,
        })
        second_args.fixture_composer = None
        second_args.allow_fixture_composer = False

        def no_page_fetch(_url: str, _timeout: float):
            raise AssertionError("fresh cached declaration must not fetch the page again")

        def no_resolver_fetch(_url: str, _timeout: float):
            raise AssertionError("fresh cached declaration must not fetch the resolver again")

        code, checkpoint = MODULE.process(
            second_args, fetcher=no_page_fetch, resolver_fetcher=no_resolver_fetch,
            sleeper=lambda _delay: None,
        )
        self.assertEqual(code, 0, checkpoint)
        self.assertEqual(checkpoint["status"], "ready")
        self.assertEqual(checkpoint["attempts_consumed"], 0)
        self.assertEqual(len(page_calls), 1)
        self.assertEqual(len(resolver_calls), 1)
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual(len(evidence["records"]), 1)
        self.assertEqual(len(evidence["records"][0]["operations"]), 2)
        self.assertEqual(evidence["records"][0]["operations"][:1], candidate["operations"][:1])
        receipt = json.loads((self.output_dir / "composition-receipt.json").read_text())
        self.assertEqual(receipt["status"], "ready_scoped")
        composed = json.loads((self.output_dir / "composed-candidate.registry.json").read_text())
        self.assertEqual(len(composed), 1)
        self.assertEqual(len(composed[0]["operations"]), 2)

        composer_spec = importlib.util.spec_from_file_location(
            "seoul_operationless_actual_composer", ACTUAL_COMPOSER,
        )
        assert composer_spec is not None and composer_spec.loader is not None
        composer = importlib.util.module_from_spec(composer_spec)
        composer_spec.loader.exec_module(composer)
        provider_index = json.loads(self.provider_index_path.read_text(encoding="utf-8"))
        pointer_root = self.pointer_only_c_root()
        first_bundle_dir = self.assert_c_processor_bundle_accepts(
            checkpoint, [baseline], [candidate], provider_index, evidence, composer,
            root=pointer_root,
        )

        # The self-reported semantic decision is not baseline authority. A
        # producer can rehash every output and claim this newly added row was
        # unchanged, but the actual composition baseline is the empty array.
        def forge_unchanged_without_a_baseline(bundle_dir: pathlib.Path) -> None:
            (bundle_dir / "ready-scope.registry.json").write_bytes(b"[]")
            composed_rows = json.loads(
                (bundle_dir / "composed-candidate.registry.json").read_text(encoding="utf-8"),
            )
            record_sha = composer._record_hash(composed_rows[0])
            semantic_path = bundle_dir / "semantic-diff.json"
            semantic = json.loads(semantic_path.read_text(encoding="utf-8"))
            decision = next(
                item for item in semantic["api_decisions"]
                if item.get("api_key") == {"provider": "data.go.kr", "id": "15056854"}
            )
            decision.update({
                "disposition": "unchanged",
                "baseline_record_sha256": record_sha,
                "composed_record_sha256": record_sha,
            })
            semantic_path.write_bytes(MODULE.canonical_json(semantic) + b"\n")

        unrelated_canonical = json.dumps(
            [self.old_link], ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        unrelated_identity = {
            "main_sha": "a" * 40,
            "registry_path": "data/data-go-kr.registry.json",
            "registry_bytes": len(unrelated_canonical),
            "registry_sha256": MODULE.sha256_bytes(unrelated_canonical),
        }
        self.assert_c_processor_bundle_accepts(
            checkpoint, [], [candidate], provider_index, evidence, composer,
            bundle_mutator=forge_unchanged_without_a_baseline,
            expected_rejection="processor Seoul unchanged decision differs from authenticated composition-baseline bytes",
            root=pointer_root,
            current_canonical=(unrelated_identity, unrelated_canonical),
        )

        # A later observation can compare the same cached declaration against
        # the now-persisted two-operation baseline. The local cached proof is
        # reused without a page/resolver call or retry-budget charge; the
        # complete current composition is no-change and therefore has no ready
        # target row to publish.
        later_at = "2026-10-02T10:00:00Z"
        self.now = later_at
        self.write_real_composer_inputs(
            [composed[0]], [candidate], later_at,
            baseline_bytes=(first_bundle_dir / "composed-candidate.registry.json").read_bytes(),
        )
        no_change_args = self.args(run_id="101003", **{
            "--composer": ACTUAL_COMPOSER,
            "--resume-enrichment-evidence": cached_evidence_path,
        })
        no_change_args.fixture_composer = None
        no_change_args.allow_fixture_composer = False
        code, no_change_checkpoint = MODULE.process(
            no_change_args,
            fetcher=no_page_fetch,
            resolver_fetcher=no_resolver_fetch,
            sleeper=lambda _delay: None,
        )
        self.assertEqual(code, 0, no_change_checkpoint)
        self.assertEqual(no_change_checkpoint["status"], "no-change")
        self.assertEqual(no_change_checkpoint["attempts_consumed"], 0)
        self.assertEqual(no_change_checkpoint["outcome"]["pending_count"], 0)
        no_change_receipt = json.loads((self.output_dir / "composition-receipt.json").read_text())
        self.assertEqual(no_change_receipt["status"], "no_change")
        no_change_ready = json.loads((self.output_dir / "ready-scope.registry.json").read_text())
        self.assertEqual(no_change_ready, [])
        no_change_evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        no_change_composer_spec = importlib.util.spec_from_file_location(
            "seoul_no_change_actual_composer", ACTUAL_COMPOSER,
        )
        assert no_change_composer_spec is not None and no_change_composer_spec.loader is not None
        no_change_composer = importlib.util.module_from_spec(no_change_composer_spec)
        no_change_composer_spec.loader.exec_module(no_change_composer)
        no_change_provider_index = json.loads(self.provider_index_path.read_text(encoding="utf-8"))
        self.assert_c_processor_bundle_accepts(
            no_change_checkpoint, [composed[0]], [candidate], no_change_provider_index,
            no_change_evidence, no_change_composer, root=pointer_root,
        )

        # A mixed output has a real, separately authenticated composition
        # baseline. The declared Seoul row remains unchanged while an unrelated
        # API changes; the local cache is reused without fresh HTTP attempts.
        full_registry = json.loads(HISTORICAL_REGISTRY.read_text(encoding="utf-8"))
        other_baseline = copy.deepcopy(next(row for row in full_registry if row["id"] == "15000021"))
        other_candidate = copy.deepcopy(other_baseline)
        other_candidate["priority"] = "P1" if other_candidate["priority"] != "P1" else "P2"
        mixed_baseline = [copy.deepcopy(composed[0]), other_baseline]
        mixed_candidate = [copy.deepcopy(candidate), other_candidate]
        mixed_baseline_bytes = json.dumps(
            mixed_baseline, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        self.write_real_composer_inputs(
            mixed_baseline, mixed_candidate, later_at,
            baseline_bytes=mixed_baseline_bytes,
        )
        mixed_args = self.args(run_id="101004", **{
            "--composer": ACTUAL_COMPOSER,
            "--resume-enrichment-evidence": cached_evidence_path,
        })
        mixed_args.fixture_composer = None
        mixed_args.allow_fixture_composer = False
        mixed_code, mixed_checkpoint = MODULE.process(
            mixed_args,
            fetcher=no_page_fetch,
            resolver_fetcher=no_resolver_fetch,
            sleeper=lambda _delay: None,
        )
        self.assertEqual(mixed_code, 0, mixed_checkpoint)
        self.assertEqual(mixed_checkpoint["status"], "ready")
        self.assertEqual(mixed_checkpoint["attempts_consumed"], 0)
        mixed_evidence = json.loads(
            (self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text(encoding="utf-8"),
        )
        mixed_composed = json.loads(
            (self.output_dir / "composed-candidate.registry.json").read_text(encoding="utf-8"),
        )
        mixed_ready = json.loads(
            (self.output_dir / "ready-scope.registry.json").read_text(encoding="utf-8"),
        )
        self.assertEqual(len(mixed_ready), 1)
        self.assertEqual(mixed_ready[0]["id"], "15000021")
        self.assertEqual(
            next(row for row in mixed_composed if row["id"] == "15056854"),
            composed[0],
        )
        mixed_identity = {
            "main_sha": "b" * 40,
            "registry_path": "data/data-go-kr.registry.json",
            "registry_bytes": len(mixed_baseline_bytes),
            "registry_sha256": MODULE.sha256_bytes(mixed_baseline_bytes),
        }
        self.assert_c_processor_bundle_accepts(
            mixed_checkpoint, mixed_baseline, mixed_candidate, no_change_provider_index,
            mixed_evidence, no_change_composer, root=pointer_root,
            current_canonical=(mixed_identity, mixed_baseline_bytes),
        )

        def forge_authenticated_composition_baseline_digest(bundle_dir: pathlib.Path) -> None:
            semantic_path = bundle_dir / "semantic-diff.json"
            semantic = json.loads(semantic_path.read_text(encoding="utf-8"))
            decision = next(
                item for item in semantic["api_decisions"]
                if item.get("api_key") == {"provider": "data.go.kr", "id": "15056854"}
            )
            decision["baseline_record_sha256"] = "0" * 64
            semantic_path.write_bytes(MODULE.canonical_json(semantic) + b"\n")

        self.assert_c_processor_bundle_accepts(
            mixed_checkpoint, mixed_baseline, mixed_candidate, no_change_provider_index,
            mixed_evidence, no_change_composer,
            bundle_mutator=forge_authenticated_composition_baseline_digest,
            expected_rejection="does not bind the authenticated baseline row",
            root=pointer_root,
            current_canonical=(mixed_identity, mixed_baseline_bytes),
        )

        # Once the complete mixed result itself is current canonical, the
        # caller may terminate as already-canonical. Its larger total size is
        # not compared to the old composition-baseline size.
        mixed_composed_bytes = (
            self.output_dir / "composed-candidate.registry.json"
        ).read_bytes()
        mixed_current_identity = {
            "main_sha": "c" * 40,
            "registry_path": "data/data-go-kr.registry.json",
            "registry_bytes": len(mixed_composed_bytes),
            "registry_sha256": MODULE.sha256_bytes(mixed_composed_bytes),
        }
        self.assertNotEqual(len(mixed_composed_bytes), len(mixed_baseline_bytes))
        self.assert_c_processor_bundle_accepts(
            mixed_checkpoint, mixed_baseline, mixed_candidate, no_change_provider_index,
            mixed_evidence, no_change_composer, root=pointer_root,
            current_canonical=(mixed_current_identity, mixed_composed_bytes),
            allow_terminal_noop=True,
        )


    def test_seoul_cached_declaration_uses_no_http_or_retry_budget_and_keeps_source_cursor(self) -> None:
        import importlib.util

        subject = json.loads(HISTORICAL_REGISTRY.read_text(encoding="utf-8"))
        subject = next(row for row in subject if row["id"] == "15056854")
        baseline = copy.deepcopy(subject)
        candidate = copy.deepcopy(subject)
        # Treat the pinned target as a newly observed catalogue row so the
        # first pass legitimately acquires its page/resolver cache.
        self.baseline_path.write_text("[]", encoding="utf-8")
        self.candidate_path.write_text(json.dumps([candidate]), encoding="utf-8")
        self.provider_index_path.write_bytes((ROOT / "data/provider-index.json").read_bytes())
        self.write_observation(self.now)

        helper = MODULE.SEOUL_DECLARATION
        page_url = helper.PAGE_URL
        detail_id = subject["source"]["raw"]["id"]
        page_body = (
            f'<button type="button" onclick="fn_goUrlLink(\'15056854\')">Open</button>'
            '<input type="hidden" id="publicDataPk" value="15056854">'
            f'<input type="hidden" id="publicDataDetailPk" value="{detail_id}">'
        ).encode("utf-8")
        resolver_body = json.dumps({
            "publicDataDetailPk": detail_id,
            "linkUrl": helper.DECLARATION["subject"]["source_metadata_target"],
            "status": True,
        }, separators=(",", ":")).encode("utf-8")
        physical_calls: list[str] = []

        def page_fetch(url: str, _timeout: float):
            physical_calls.append("page")
            return MODULE.DetailPageObservation(
                body=page_body.decode("utf-8"), page_url=url, effective_url=url,
                page_sha256=MODULE.sha256_bytes(page_body), observed_at=self.now, page_bytes=page_body,
            )

        def resolver_fetch(url: str, _timeout: float):
            physical_calls.append("resolver")
            return MODULE.LinkResolverObservation(body=resolver_body, request_url=url, effective_url=url, observed_at=self.now)

        first_code, first = MODULE.process(
            self.args(run_id="201"), fetcher=page_fetch, resolver_fetcher=resolver_fetch,
            sleeper=lambda _delay: None,
        )
        self.assertEqual(first_code, 0, first)
        self.assertEqual(physical_calls, ["page", "resolver"])
        self.assertEqual(first["attempts_consumed"], 2)
        first_evidence_path = self.output_dir / "upstream-catalogue-enrichment-evidence.json"
        first_evidence = json.loads(first_evidence_path.read_text(encoding="utf-8"))
        prior_record = first_evidence["records"][0]
        cached_link_metadata = prior_record["declaration_provenance"]["page_resolver"]

        # Model a digest-bound legacy cache that retained the authenticated
        # page/resolver chain as an unresolved outcome. The declaration can be
        # completed locally from those bytes; it does not spend another page
        # or resolver request when the retry counter is already exhausted.
        old_evidence = {
            key: copy.deepcopy(value) for key, value in first_evidence.items()
            if key not in {"records", "worker_outcomes"}
        }
        old_evidence["records"] = []
        old_evidence["worker_outcomes"] = [{
            "api_key": {"provider": "data.go.kr", "id": "15056854"},
            "status": "quarantined",
            "source_sha256": MODULE.source_fingerprint(candidate),
            "guide_sha256": None,
            "failure_diagnostic": {"code": "resolved_link_operation_contract_unproven", "phase": "resolver"},
            "link_metadata": cached_link_metadata,
        }]
        bad_source_identity = copy.deepcopy(candidate)
        bad_source_identity["source"]["raw"]["id"] = "uddi:unrelated-dataset"
        with self.assertRaisesRegex(ValueError, "resume_seoul_cached_declaration_binding_invalid"):
            MODULE.materialize_cached_seoul_declaration(
                bad_source_identity, old_evidence["worker_outcomes"][0],
                now=MODULE.parse_timestamp(self.now),
                registered_hosts=MODULE.DETAIL_HELPERS.registered_hosts(json.loads(self.provider_index_path.read_text())),
            )
        stale_outcome = copy.deepcopy(old_evidence["worker_outcomes"][0])
        stale_outcome["link_metadata"]["page"]["observed_at"] = "2026-08-01T10:00:00Z"
        stale_outcome["link_metadata"]["resolver"]["observed_at"] = "2026-08-01T10:00:00Z"
        self.assertIsNone(MODULE.materialize_cached_seoul_declaration(
            candidate, stale_outcome,
            now=MODULE.parse_timestamp(self.now),
            registered_hosts=MODULE.DETAIL_HELPERS.registered_hosts(json.loads(self.provider_index_path.read_text())),
        ))
        first_evidence_path.write_text(json.dumps(old_evidence, ensure_ascii=False), encoding="utf-8")
        generation_path = self.state_dir / "sources/data_go_kr/generations" / f"{first['generation_id']}.json"
        bound_owner = json.loads(generation_path.read_text(encoding="utf-8"))
        evidence_digest = MODULE.file_sha256(first_evidence_path)
        evidence_entry = next(
            item for item in bound_owner["output_digests"]
            if item["path"] == first_evidence_path.name
        )
        evidence_entry.update({"sha256": evidence_digest, "bytes": first_evidence_path.stat().st_size})
        bound_owner["output_artifact"]["bundle_manifest_sha256"] = MODULE.sha256_bytes(
            MODULE.canonical_json(bound_owner["output_digests"]),
        )
        generation_path.write_text(json.dumps(MODULE.seal_checkpoint(bound_owner), sort_keys=True), encoding="utf-8")

        index_path = self.state_dir / "sources/data_go_kr/index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        index["detail_queue_cursor"] = 19
        index["detail_retry_state"]["15056854"] = {
            "source_sha256": MODULE.source_fingerprint(candidate),
            "guide_sha256": None,
            "attempts": 3,
            "last_attempt_at": self.now,
            "failure_diagnostic": {"code": "resolved_link_operation_contract_unproven", "phase": "resolver"},
        }
        retry_before = copy.deepcopy(index["detail_retry_state"]["15056854"])
        index_path.write_text(json.dumps(index, sort_keys=True), encoding="utf-8")

        # A changed source policy creates a new processor generation while the
        # candidate/source row and the cache remain exactly the same.
        alternate_policy = self.root / "source-policy-with-new-generation.json"
        alternate_policy.write_text(json.dumps(json.loads(self.policy_path.read_text()), indent=2) + "\n", encoding="utf-8")
        self.assertNotEqual(MODULE.file_sha256(alternate_policy), MODULE.file_sha256(self.policy_path))
        claim_args = self.args(run_id="202")
        claim_args.source_policy = alternate_policy
        claim_args.resume_enrichment_evidence = first_evidence_path
        claim_args.claim_only = True
        forbidden = lambda *_args, **_kwargs: self.fail("cached local declaration must not issue HTTP")
        claim_code, claimed = MODULE.process(
            claim_args, fetcher=forbidden, resolver_fetcher=forbidden, sleeper=lambda _delay: None,
        )
        self.assertEqual(claim_code, 0, claimed)
        self.assertEqual(claimed["attempts_consumed"], 0)
        self.assertEqual(claimed["attempts_by_id"], {})
        self.assertEqual(claimed["detail_queue_cursor"], 19)
        self.assertEqual(claimed["request_reservation"]["records"], [])

        worker_args = copy.deepcopy(claim_args)
        worker_args.claim_only = False
        worker_args.require_durable_reservation = True
        worker_code, worker = MODULE.process(
            worker_args, fetcher=forbidden, resolver_fetcher=forbidden, sleeper=lambda _delay: None,
        )
        self.assertEqual(worker_code, 0, worker)
        self.assertEqual(worker["attempts_consumed"], 0)
        self.assertEqual(worker["attempts_by_id"], {})
        self.assertEqual(worker["detail_queue_cursor"], 19)
        after_index = json.loads(index_path.read_text(encoding="utf-8"))
        self.assertEqual(after_index["detail_retry_state"]["15056854"], retry_before)
        self.assertEqual(after_index["detail_queue_cursor"], 19)

        cached_result = json.loads(first_evidence_path.read_text(encoding="utf-8"))
        self.assertEqual(len(cached_result["records"]), 1)
        self.assertEqual(len(cached_result["records"][0]["operations"]), 2)
        self.assertEqual(cached_result["records"][0]["operations"][:1], baseline["operations"][:1])
        self.assertTrue(cached_result["records"][0]["declaration_provenance"])

        composer_spec = importlib.util.spec_from_file_location(
            "seoul_cached_test_composer", ROOT / "scripts/compose-upstream-catalogue-candidate.py",
        )
        assert composer_spec is not None and composer_spec.loader is not None
        composer = importlib.util.module_from_spec(composer_spec)
        composer_spec.loader.exec_module(composer)
        provider_index = json.loads(self.provider_index_path.read_text(encoding="utf-8"))
        validated = composer.validate_enrichment_evidence(
            cached_result,
            candidate_by_key={("data.go.kr", candidate["id"]): candidate},
            baseline_by_key={},
            candidate_sha256=MODULE.file_sha256(self.candidate_path),
            provider_index_sha256=MODULE.file_sha256(self.provider_index_path),
            hosts=composer.registered_hosts(provider_index),
            registry_schema=composer.load_json(composer.REGISTRY_SCHEMA),
        )
        self.assertNotIn("_binding_error", validated[("data.go.kr", "15056854")])
        self.assert_c_processor_bundle_accepts(
            worker, [], [candidate], provider_index, cached_result, composer,
            root=self.pointer_only_c_root(),
        )

    def test_resume_rejects_resolver_diagnostic_when_metadata_chain_is_missing(self) -> None:
        page_url = "https://www.data.go.kr/data/2/openapi.do"
        page_bytes = (
            '<button onclick="fn_goUrlLink(\'2\')">Open</button>'
            '<input type="hidden" id="publicDataPk" value="2">'
            '<input type="hidden" id="publicDataDetailPk" value="uddi:fixture-2">'
        ).encode("utf-8")
        resolver_bytes = json.dumps({
            "publicDataDetailPk": "uddi:fixture-2",
            "linkUrl": "http://api.example.gov/catalogue/landing",
            "status": True,
        }, separators=(",", ":")).encode("utf-8")
        self.provider_index_path.write_text(json.dumps({
            "adapters": [{"name": "example", "hosts": ["api.example.gov"]}],
        }), encoding="utf-8")

        def page_fetch(url: str, _timeout: float):
            return MODULE.DetailPageObservation(
                body=page_bytes.decode("utf-8"), page_url=url, effective_url=url,
                page_sha256=MODULE.sha256_bytes(page_bytes), observed_at=self.now, page_bytes=page_bytes,
            )

        def resolver_fetch(url: str, _timeout: float):
            return MODULE.LinkResolverObservation(
                body=resolver_bytes, request_url=url, effective_url=url, observed_at=self.now,
            )

        code, checkpoint = MODULE.process(
            self.args(), fetcher=page_fetch, resolver_fetcher=resolver_fetch, sleeper=lambda _delay: None,
        )
        self.assertEqual(code, 2)
        evidence_path = self.output_dir / "upstream-catalogue-enrichment-evidence.json"
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        self.assertEqual(
            evidence["worker_outcomes"][0]["failure_diagnostic"]["code"],
            "resolved_link_operation_contract_unproven",
        )
        original_evidence = copy.deepcopy(evidence)

        def rebind_evidence(value: dict) -> None:
            evidence_path.write_text(json.dumps(value), encoding="utf-8")
            evidence_sha = MODULE.file_sha256(evidence_path)
            for output in checkpoint["output_digests"]:
                if output["path"] == evidence_path.name:
                    output["sha256"] = evidence_sha
                    break
            checkpoint["output_artifact"]["bundle_manifest_sha256"] = MODULE.sha256_bytes(
                MODULE.canonical_json(checkpoint["output_digests"]),
            )
            owner_path = self.checkpoint_path(checkpoint)
            owner_path.write_text(json.dumps(MODULE.seal_checkpoint(checkpoint)), encoding="utf-8")

        stripped_contract_failure = copy.deepcopy(original_evidence)
        stripped_contract_failure["worker_outcomes"][0]["failure_diagnostic"].pop("contract_failure")
        rebind_evidence(stripped_contract_failure)
        with self.assertRaisesRegex(ValueError, "resume_worker_contract_failure_binding_mismatch"):
            MODULE.validated_resume_records(
                evidence_path,
                checkpoint=checkpoint,
                state_dir=self.state_dir,
                source_id="data_go_kr",
                checkpoint_schema=json.loads(
                    (ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text(encoding="utf-8"),
                ),
                provider_index_sha256=MODULE.file_sha256(self.provider_index_path),
                candidate_by_id={self.new_link["id"]: self.new_link},
                registered_hosts={"api.example.gov"},
                now=MODULE.parse_timestamp(self.now),
            )
        rebind_evidence(original_evidence)

        secret_evidence = copy.deepcopy(original_evidence)
        secret_metadata = secret_evidence["worker_outcomes"][0]["link_metadata"]
        secret_url = "http://api.example.gov/catalogue/landing?client%5Fsecret=SYNTHETIC_TEST_VALUE"
        secret_metadata["resolver"]["resolved_url"] = secret_url
        secret_metadata["resolver"]["resolved_url_sha256"] = MODULE.sha256_bytes(secret_url.encode("utf-8"))
        rebind_evidence(secret_evidence)

        checkpoint_schema = json.loads(
            (ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text(encoding="utf-8"),
        )
        with self.assertRaisesRegex(ValueError, "resume_worker_link_metadata_invalid"):
            MODULE.validated_resume_records(
                evidence_path,
                checkpoint=checkpoint,
                state_dir=self.state_dir,
                source_id="data_go_kr",
                checkpoint_schema=checkpoint_schema,
                provider_index_sha256=checkpoint["generation_inputs"]["adapter_revision"],
                candidate_by_id={"2": self.new_link},
                registered_hosts={"api.example.gov"},
                now=MODULE.parse_timestamp(self.now),
            )

        evidence = copy.deepcopy(original_evidence)
        evidence["worker_outcomes"][0].pop("link_metadata")
        rebind_evidence(evidence)

        # Rebind the altered bytes to an otherwise valid owner to exercise the
        # resume validator's semantic rule, not only its digest guard.
        stripped_checkpoint = copy.deepcopy(checkpoint)
        stripped_checkpoint["detail_records"][0].pop("link_metadata")
        MODULE.seal_checkpoint(stripped_checkpoint)
        with self.assertRaises(jsonschema.ValidationError):
            MODULE.verify_checkpoint(stripped_checkpoint, checkpoint_schema)
        with self.assertRaisesRegex(ValueError, "resume_worker_link_metadata_missing"):
            MODULE.validated_resume_records(
                evidence_path,
                checkpoint=checkpoint,
                state_dir=self.state_dir,
                source_id="data_go_kr",
                checkpoint_schema=checkpoint_schema,
                provider_index_sha256=checkpoint["generation_inputs"]["adapter_revision"],
                candidate_by_id={"2": self.new_link},
                registered_hosts={"api.example.gov"},
                now=MODULE.parse_timestamp(self.now),
            )

    def test_unbound_resume_cache_persists_typed_quarantine_before_reservation(self) -> None:
        resume_dir = self.root / "unbound-resume"
        resume_dir.mkdir()
        resume_path = resume_dir / "upstream-catalogue-enrichment-evidence.json"
        resume_path.write_text(json.dumps({"records": []}), encoding="utf-8")
        provider_calls: list[str] = []

        def unexpected_provider_call(url: str, _timeout: float):
            provider_calls.append(url)
            self.fail("resume-cache validation must finish before provider requests")

        code, checkpoint = self.invoke(
            fetcher=unexpected_provider_call,
            **{"--resume-enrichment-evidence": resume_path},
        )
        diagnostic = {
            "version": 1,
            "phase": "resume_parent_cache",
            "code": "resume_artifact_unbound",
        }
        self.assertEqual(code, 3)
        self.assertEqual(checkpoint["status"], "quarantined")
        self.assertEqual(checkpoint["outcome"]["reason"], "valueerror")
        self.assertEqual(checkpoint["outcome"]["resume_validation_diagnostic"], diagnostic)
        self.assertIsNone(checkpoint["request_reservation"])
        self.assertEqual(checkpoint["attempts_consumed"], 0)
        self.assertEqual(checkpoint["attempts_by_id"], {})
        self.assertEqual(provider_calls, [])

        schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text())
        checkpoint_path = self.checkpoint_path(checkpoint)
        persisted_bytes = checkpoint_path.read_bytes()
        persisted = json.loads(persisted_bytes)
        self.assertEqual(persisted, checkpoint)
        self.assertIs(MODULE.verify_checkpoint(persisted, schema), persisted)
        self.assertEqual(checkpoint_path.read_bytes(), persisted_bytes)
        self.assertNotIn("SECRET", persisted_bytes.decode("utf-8"))

        invalid_diagnostics = (
            {"version": 1, "phase": "resume_parent_cache", "code": "secret-path"},
            {"version": 1, "phase": "parent_cache_merge", "code": "resume_artifact_unbound"},
            {**diagnostic, "message": "secret-path"},
        )
        for invalid in invalid_diagnostics:
            with self.subTest(invalid=invalid):
                tampered = copy.deepcopy(checkpoint)
                tampered["outcome"]["resume_validation_diagnostic"] = invalid
                MODULE.seal_checkpoint(tampered)
                with self.assertRaises(jsonschema.ValidationError):
                    MODULE.verify_checkpoint(tampered, schema)

    def test_legacy_quarantine_checkpoint_remains_sealed_without_diagnostic_backfill(self) -> None:
        code, checkpoint = self.invoke(**{"--artifact-expires-at": "2026-09-30T00:00:00Z"})
        self.assertEqual(code, 3)
        self.assertEqual(checkpoint["status"], "quarantined")
        self.assertEqual(checkpoint["outcome"]["reason"], "input_expired")
        self.assertNotIn("resume_validation_diagnostic", checkpoint["outcome"])

        checkpoint_path = self.checkpoint_path(checkpoint)
        before = checkpoint_path.read_bytes()
        schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text())
        persisted = json.loads(before)
        self.assertIs(MODULE.verify_checkpoint(persisted, schema), persisted)
        self.assertEqual(checkpoint_path.read_bytes(), before)
        replay_code, replay = self.invoke(**{"--artifact-expires-at": "2026-09-30T00:00:00Z"})
        self.assertEqual(replay_code, 3)
        self.assertNotIn("resume_validation_diagnostic", replay["outcome"])
        self.assertEqual(checkpoint_path.read_bytes(), before)

    def test_wrong_current_template_button_cannot_fall_back_to_legacy_anchor(self) -> None:
        page_url = "https://www.data.go.kr/data/2/openapi.do"
        body = (
            '<button onclick="fn_goUrlLink(\'999\')">Open</button>'
            '<input type="hidden" id="publicDataPk" value="2">'
            '<input type="hidden" id="publicDataDetailPk" value="uddi:fixture-2">'
            '<a href="https://api.example.gov/legacy" onclick="fn_LinkApiRequest()">Legacy</a>'
        )
        page_calls: list[str] = []

        def page_fetch(url: str, _timeout: float):
            page_calls.append(url)
            raw = body.encode("utf-8")
            return MODULE.DetailPageObservation(
                body=body, page_url=url, effective_url=url,
                page_sha256=MODULE.sha256_bytes(raw), observed_at=self.now, page_bytes=raw,
            )

        def forbidden_resolver(_url: str, _timeout: float):
            self.fail("a mismatched current-template button must not invoke the resolver")

        code, _checkpoint = MODULE.process(
            self.args(), fetcher=page_fetch, resolver_fetcher=forbidden_resolver, sleeper=lambda _delay: None,
        )
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual(code, 2)
        self.assertEqual(page_calls, [page_url])
        self.assertEqual(evidence["records"], [])
        self.assertEqual(evidence["worker_outcomes"][0]["failure_diagnostic"]["code"], "contract_or_parse_error")

    def test_resolver_transport_disables_ambient_proxy_credentials(self) -> None:
        class ResolverResponse(FakeResponse):
            def __init__(self) -> None:
                super().__init__(body=b'{"status":true}')
                self.headers = {"Content-Type": "application/json", "Content-Length": str(len(self.body))}

            def getcode(self) -> int:
                return 200

            def geturl(self) -> str:
                return "https://www.data.go.kr/tcs/dss/selectApiLinkUrl.do?publicDataPk=2"

        response = ResolverResponse()
        opener = FakeOpener(response)
        captured: dict[str, Any] = {}

        def build_opener(*handlers):
            captured["handlers"] = handlers
            return opener

        with mock.patch.dict(os.environ, {
            "https_proxy": "https://user:secret@proxy.invalid:8443",
            "HTTPS_PROXY": "https://user:secret@proxy.invalid:8443",
        }), mock.patch.object(MODULE.urllib.request, "build_opener", side_effect=build_opener):
            result = MODULE.fetch_link_resolver(
                "https://www.data.go.kr/tcs/dss/selectApiLinkUrl.do?publicDataPk=2",
            )
        self.assertEqual(result.body, b'{"status":true}')
        proxy_handlers = [item for item in captured["handlers"] if isinstance(item, urllib.request.ProxyHandler)]
        self.assertEqual(len(proxy_handlers), 1)
        self.assertEqual(proxy_handlers[0].proxies, {})
        self.assertFalse(opener.request.has_header("Proxy-Authorization"))
        self.assertEqual(opener.timeout, MODULE.DEFAULT_TIMEOUT_SECONDS)

    def invoke(self, *, run_id: str = "101", fetcher=None, **overrides):
        return MODULE.process(self.args(run_id=run_id, **overrides), fetcher=fetcher or self.successful_fetch, sleeper=lambda _delay: None)

    def checkpoint_path(self, checkpoint: dict) -> pathlib.Path:
        return self.state_dir / "sources/data_go_kr/generations" / f"{checkpoint['generation_id']}.json"

    def _bound_derivation_parent(
        self, checkpoint: dict[str, Any], evidence_path: pathlib.Path, evidence_bytes: bytes,
        *, artifact_id: str,
    ) -> dict[str, Any]:
        evidence_path.write_bytes(evidence_bytes)
        checkpoint = copy.deepcopy(checkpoint)
        output = next(
            item for item in checkpoint["output_digests"]
            if item["path"] == evidence_path.name
        )
        output.update({"sha256": MODULE.sha256_bytes(evidence_bytes), "bytes": len(evidence_bytes)})
        checkpoint["output_artifact"].update({
            "artifact_id": artifact_id,
            "name": f"upstream-catalogue-processing-{checkpoint['output_artifact']['run_id']}-1",
        })
        checkpoint["output_artifact"]["bundle_manifest_sha256"] = MODULE.sha256_bytes(
            MODULE.canonical_json(checkpoint["output_digests"]),
        )
        checkpoint = MODULE.seal_checkpoint(checkpoint)
        self.checkpoint_path(checkpoint).write_bytes(MODULE.canonical_json(checkpoint) + b"\n")
        return checkpoint

    def _derivation_parent_fixture(
        self, *, resume_mutator=None, canonical_mutator=None,
        first_endpoint: str = "https://api.example.gov/detail-a",
        second_endpoint: str = "https://api.example.gov/detail-b",
    ) -> dict[str, Any]:
        """Build one real fixture B0 and one explicitly synthetic same-A B1.

        B1 is a sealed test graph node, not a claim that a second processor run
        or live collector observation occurred. Only the external derivation
        preflight is mocked by the persistence tests; source, checkpoint,
        lineage-graph, retention, cache, outcome, and merge validation stay real.
        """
        first_code, first = self.invoke(
            fetcher=lambda _url, _timeout: (
                f'<a href="{first_endpoint}" onclick="fn_LinkApiRequest()">API</a>'
            ),
        )
        self.assertEqual(first_code, 0, first)
        first_bytes = (self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_bytes()

        resume_dir = self.root / "resume-parent-bundle"
        canonical_dir = self.root / "canonical-parent-bundle"
        resume_dir.mkdir()
        canonical_dir.mkdir()
        resume_path = resume_dir / "upstream-catalogue-enrichment-evidence.json"
        canonical_path = canonical_dir / "upstream-catalogue-enrichment-evidence.json"

        def changed_bytes(raw: bytes, mutator) -> bytes:
            value = json.loads(raw)
            if mutator is not None:
                mutator(value)
            return MODULE.canonical_json(value) + b"\n"

        def alternate_contribution(evidence: dict[str, Any]) -> None:
            operation_record = evidence["records"][0]
            operation = operation_record["operations"][0]
            operation["endpoint"] = second_endpoint
            operation["source"]["raw"]["operation_url"] = second_endpoint
            operation_record["operations_sha256"] = MODULE.sha256_bytes(
                MODULE.canonical_json(operation_record["operations"]),
            )

        def synthetic_canonical(evidence: dict[str, Any]) -> None:
            alternate_contribution(evidence)
            if canonical_mutator is not None:
                canonical_mutator(evidence)

        resume_bytes = changed_bytes(first_bytes, resume_mutator)
        canonical_bytes = changed_bytes(first_bytes, synthetic_canonical)
        first = self._bound_derivation_parent(
            first, resume_path, resume_bytes, artifact_id="9001",
        )

        checkpoint_schema = json.loads(
            (ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text(encoding="utf-8"),
        )

        def persist_checkpoint(checkpoint: dict[str, Any]) -> dict[str, Any]:
            sealed = MODULE.seal_checkpoint(checkpoint)
            MODULE.verify_checkpoint(sealed, checkpoint_schema)
            self.checkpoint_path(sealed).write_bytes(MODULE.canonical_json(sealed) + b"\n")
            return sealed

        # The fixture processor has no Actions artifact response. Bind one
        # tiny synthetic A artifact row to its real fixture checkpoint so the
        # production admission validator can resolve the immutable subject.
        producer_id = str(first["last_observation"]["producer_run_id"])
        input_artifact = first["input_artifacts"][0]
        input_artifact.update({
            "run_id": producer_id,
            "name": f"upstream-catalog-refresh-{producer_id}",
            "artifact_id": "654321",
        })
        first = persist_checkpoint(first)

        index_path = self.state_dir / "sources/data_go_kr/index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        attempt = 1
        observed_at = first["last_observation"]["observed_at"]
        admission = MODULE.validate_admission_row({
            "admission_id": MODULE.admission_id(
                producer_id, attempt, first["last_observation"]["refresh_evidence_sha256"],
            ),
            "producer_run_id": producer_id,
            "run_attempt": attempt,
            "head_sha": "a" * 40,
            "run_started_at": "2026-10-01T09:59:00Z",
            "artifact_id": input_artifact["artifact_id"],
            "artifact_name": input_artifact["name"],
            "artifact_expires_at": input_artifact["expires_at"],
            "artifact_digest_sha256": "d" * 64,
            "artifact_size_bytes": 64,
            "refresh_evidence_sha256": first["last_observation"]["refresh_evidence_sha256"],
            "observed_at": observed_at,
            "generation_id": first["generation_id"],
            "candidate_sha256": first["generation_inputs"]["candidate_sha256"],
            "admitted_at": self.now,
        })
        MODULE.add_admission(index, admission, now=self.now)
        index["collector_handoff"] = MODULE.validate_ledger(index["collector_handoff"])
        self.assertEqual(index["collector_handoff"]["admitted_observations"], [admission])
        self.assertEqual(admission["generation_id"], first["generation_id"])
        self.assertEqual(admission["observed_at"], first["observed_at"])
        self.assertEqual(admission["refresh_evidence_sha256"], input_artifact["evidence_sha256"])
        self.assertEqual(admission["candidate_sha256"], input_artifact["candidate_sha256"])

        original_observation = MODULE.DERIVATION.original_observation_from_checkpoint(first, admission)
        first_evidence = json.loads(resume_bytes)
        resume_reference = MODULE.DERIVATION.processor_parent_reference(
            first, repository="StatPan/datapan-registry",
            original_observation=original_observation,
            enrichment_evidence=first_evidence, enrichment_evidence_bytes=resume_bytes,
        )

        def parent_readback(parent: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            composed = next(
                row for row in parent["output_digests"]
                if row["path"] == "composed-candidate.registry.json"
            )
            manifest_sha256 = "e" * 64
            readback = {
                "repository": "StatPan/datapan-registry",
                "journal_ref_sha": "a" * 40,
                "journal_sha256": "b" * 64,
                "journal_record_index": 0,
                "journal_record_sha256": "c" * 64,
                "canonical_producer_generation_id": parent["generation_id"],
                "source_id": parent["source_id"],
                "source_scope": parent["source_scope"],
                "registry_path": "data/data-go-kr.registry.json",
                "registry_bytes": composed["bytes"],
                "registry_sha256": composed["sha256"],
                "manifest_sha256": manifest_sha256,
                "pr_number": 1,
                "pr_branch": "fixture/777",
                "pr_body_sha256": "f" * 64,
                "pr_head_sha": "1" * 40,
                "merge_sha": "2" * 40,
                "merge_ack_run_id": 37548691738,
                "merge_ack_run_attempt": 1,
                "merge_ack_run_url": "https://github.com/StatPan/datapan-registry/actions/runs/37548691738/attempts/1",
                "merge_ack_observed_at": self.now,
                "merge_ack_manifest_sha256": manifest_sha256,
                "merge_ack_source_sha": "2" * 40,
            }
            baseline = {
                "main_sha": "3" * 40,
                "manifest_sha256": manifest_sha256,
                "registry_path": readback["registry_path"],
                "registry_sha256": composed["sha256"],
                "registry_bytes": composed["bytes"],
            }
            return readback, baseline

        b0_readback, b0_baseline = parent_readback(first)
        b0_reference = MODULE.DERIVATION.processor_parent_reference(
            first, repository="StatPan/datapan-registry",
            original_observation=original_observation,
            enrichment_evidence=first_evidence, enrichment_evidence_bytes=resume_bytes,
        )
        b1_envelope = MODULE.DERIVATION.build_derivation_envelope(
            original_observation=original_observation,
            resume_parent_processor=b0_reference,
            canonical_parent_processor=b0_reference,
            canonical_parent_readback=b0_readback,
            composition_baseline=b0_baseline,
            derivation_processor_revision_sha256="4" * 64,
        )
        self.assertEqual(
            b1_envelope["ancestor_generation_ids"],
            [first["generation_id"]],
        )
        self.assertEqual(
            b1_envelope["resume_parent_processor"]["generation_id"],
            first["generation_id"],
        )
        self.assertEqual(
            b1_envelope["canonical_parent_processor"]["generation_id"],
            first["generation_id"],
        )
        self.assertEqual(b1_envelope["original_observation"], original_observation)

        b0_inputs = first["generation_inputs"]
        b1_generation_id, b1_inputs = MODULE.generation_identity(
            first["source_id"], first["source_scope"],
            b0_inputs["baseline_sha256"], b0_inputs["candidate_sha256"],
            b0_inputs["observation_failure_sha256"], b0_inputs["policy_sha256"],
            b0_inputs["adapter_revision"], same_observation_derivation=b1_envelope,
        )
        self.assertNotEqual(b1_generation_id, first["generation_id"])
        self.assertEqual(b1_generation_id, MODULE.sha256_bytes(MODULE.canonical_json(b1_inputs)))
        second = copy.deepcopy(first)
        second["generation_id"] = b1_generation_id
        second["generation_inputs"] = b1_inputs
        second["last_observation"] = {
            **first["last_observation"],
            # Required by the real derived-parent validator; this provenance
            # is synthetic and does not change B0's fixture execution mode.
            "collection_status": "success",
            "execution_mode": "live",
        }
        second["output_artifact"].update({
            "run_id": "102",
            "name": "upstream-catalogue-processing-102-1",
            "artifact_id": "9002",
        })
        second["outcome"] = {
            "reason": "synthetic_fixture_parent",
            "provenance": "B1 is a sealed same-A test node, not an executed processor result.",
        }
        canonical_bytes = MODULE.canonical_json(json.loads(canonical_bytes)) + b"\n"
        canonical_path.write_bytes(canonical_bytes)
        evidence_digest = next(
            item for item in second["output_digests"]
            if item["path"] == canonical_path.name
        )
        evidence_digest.update({
            "sha256": MODULE.sha256_bytes(canonical_bytes),
            "bytes": len(canonical_bytes),
        })
        second["output_artifact"]["bundle_manifest_sha256"] = MODULE.sha256_bytes(
            MODULE.canonical_json(second["output_digests"]),
        )
        second = persist_checkpoint(second)
        self.assertEqual(second["observed_at"], first["observed_at"])
        self.assertEqual(second["observation_count"], first["observation_count"])
        self.assertEqual(second["input_artifacts"], first["input_artifacts"])
        for field in (
            "baseline_sha256", "candidate_sha256", "observation_failure_sha256",
            "policy_sha256", "adapter_revision",
        ):
            self.assertEqual(second["generation_inputs"][field], first["generation_inputs"][field])
        self.assertEqual(second["last_observation"]["observed_at"], admission["observed_at"])
        self.assertEqual(second["last_observation"]["producer_run_id"], admission["producer_run_id"])
        self.assertEqual(
            second["last_observation"]["refresh_evidence_sha256"],
            admission["refresh_evidence_sha256"],
        )
        self.assertEqual(second["outcome"]["provenance"], "B1 is a sealed same-A test node, not an executed processor result.")
        second_evidence = json.loads(canonical_bytes)
        canonical_reference = MODULE.DERIVATION.processor_parent_reference(
            second, repository="StatPan/datapan-registry",
            original_observation=original_observation,
            enrichment_evidence=second_evidence, enrichment_evidence_bytes=canonical_bytes,
        )
        MODULE.DERIVATION.validate_processor_parent_checkpoint(
            b0_reference, first, original_observation=original_observation,
        )
        MODULE.DERIVATION.validate_processor_parent_checkpoint(
            canonical_reference, second, original_observation=original_observation,
        )
        b1_readback, b1_baseline = parent_readback(second)
        envelope = MODULE.DERIVATION.build_derivation_envelope(
            original_observation=original_observation,
            resume_parent_processor=b0_reference,
            canonical_parent_processor=canonical_reference,
            canonical_parent_readback=b1_readback,
            composition_baseline=b1_baseline,
            derivation_processor_revision_sha256="4" * 64,
            canonical_parent_ancestors=[first["generation_id"]],
        )
        self.assertEqual(
            envelope["ancestor_generation_ids"],
            sorted({first["generation_id"], second["generation_id"]}),
        )

        # Persist B1 beside B0 in the disposable fixture index without
        # rewriting its cursor/retry state or the one original-A admission.
        b0_row = next(
            row for row in index["generations"]
            if row.get("generation_id") == first["generation_id"]
        )
        b1_row = copy.deepcopy(b0_row)
        b1_row.update({
            "generation_id": second["generation_id"],
            "status": second["status"],
            "checkpoint": f"{second['generation_id']}.json",
            "updated_at": second["last_heartbeat_at"],
            "candidate_sha256": second["generation_inputs"]["candidate_sha256"],
        })
        index["generations"].append(b1_row)
        MODULE.atomic_write_json(index_path, index)

        ledger = MODULE.validate_ledger(index["collector_handoff"])
        self.assertEqual(len(ledger["admitted_observations"]), 1)
        ledger_snapshot = copy.deepcopy(ledger)
        checkpoints_by_id = {
            first["generation_id"]: first,
            second["generation_id"]: second,
        }

        def load_checkpoint(generation_id: str) -> dict[str, Any]:
            path = self.checkpoint_path(checkpoints_by_id[generation_id])
            return MODULE.verify_checkpoint(
                json.loads(path.read_text(encoding="utf-8")), checkpoint_schema,
            )

        def admission_for(checkpoint: dict[str, Any]) -> dict[str, Any]:
            observation = checkpoint["last_observation"]
            refs = checkpoint["input_artifacts"]
            matches = [
                row for row in ledger["admitted_observations"]
                if row["producer_run_id"] == str(observation.get("producer_run_id") or "")
                and row["refresh_evidence_sha256"] == observation.get("refresh_evidence_sha256")
                and any(
                    ref.get("run_id") == row["producer_run_id"]
                    and str(ref.get("artifact_id")) == row["artifact_id"]
                    and ref.get("evidence_sha256") == row["refresh_evidence_sha256"]
                    for ref in refs if isinstance(ref, dict)
                )
            ]
            self.assertEqual(len(matches), 1)
            return matches[0]

        protected_ids = MODULE.DERIVATION.validate_processor_parent_graph(
            [first["generation_id"], second["generation_id"]],
            load_checkpoint=load_checkpoint,
            admission_for=admission_for,
            original_observation=original_observation,
            expected_ancestor_generation_ids=envelope["ancestor_generation_ids"],
        )
        self.assertEqual(protected_ids, {first["generation_id"], second["generation_id"]})

        derivation_path = self.root / "same-observation-derivation.json"
        derivation_path.write_bytes(MODULE.canonical_json(envelope) + b"\n")
        outer_generation_id, outer_generation_inputs = MODULE.generation_identity(
            first["source_id"], first["source_scope"],
            b0_inputs["baseline_sha256"], b0_inputs["candidate_sha256"],
            b0_inputs["observation_failure_sha256"], b0_inputs["policy_sha256"],
            b0_inputs["adapter_revision"], same_observation_derivation=envelope,
        )
        prospective = copy.deepcopy(second)
        prospective.update({
            "generation_id": outer_generation_id,
            "generation_inputs": outer_generation_inputs,
            "status": "queued",
            "output_digests": [],
            "outcome": {"reason": "synthetic_prospective_only"},
        })
        prospective["output_artifact"].update({
            "run_id": "103", "name": "upstream-catalogue-processing-103",
            "artifact_id": None, "bundle_manifest_sha256": None,
        })
        prospective = MODULE.seal_checkpoint(prospective)
        MODULE.verify_checkpoint(prospective, checkpoint_schema)
        index_before_plan = index_path.read_bytes()
        parent_files_before_plan = {
            generation_id: self.checkpoint_path(checkpoint).read_bytes()
            for generation_id, checkpoint in checkpoints_by_id.items()
        }
        retained_ids = MODULE.plan_generation_retention(
            index, self.checkpoint_path(first).parent, prospective,
        )
        self.assertEqual(
            retained_ids,
            {first["generation_id"], second["generation_id"], outer_generation_id},
        )
        self.assertEqual(index["collector_handoff"], ledger_snapshot)
        self.assertEqual(index_path.read_bytes(), index_before_plan)
        self.assertEqual(
            parent_files_before_plan,
            {
                generation_id: self.checkpoint_path(checkpoint).read_bytes()
                for generation_id, checkpoint in checkpoints_by_id.items()
            },
        )

        main_root = self.root / "fixture-main"
        main_root.mkdir()
        args = self.args(run_id="101", **{
            "--processor-run-id": "103",
            "--resume-enrichment-evidence": resume_path,
            "--composition-baseline": self.baseline_path,
            "--same-observation-derivation": derivation_path,
            "--current-main-root": main_root,
            "--resume-parent-bundle-dir": resume_dir,
            "--canonical-parent-bundle-dir": canonical_dir,
        })
        return {
            "args": args, "resume_parent": first, "canonical_parent": second,
            "resume_path": resume_path, "canonical_path": canonical_path,
            "envelope": envelope, "admission": admission, "ledger": ledger_snapshot,
            "protected_ids": protected_ids, "retained_ids": retained_ids,
        }

    def _assert_derivation_quarantine(
        self, fixture: dict[str, Any], *, expected_phase: str, expected_code: str,
    ) -> dict[str, Any]:
        index_path = self.state_dir / "sources/data_go_kr/index.json"
        index_before = json.loads(index_path.read_text(encoding="utf-8"))
        cursor_before = index_before["detail_queue_cursor"]
        provider_calls: list[str] = []

        def forbidden_provider(url: str, _timeout: float):
            provider_calls.append(url)
            raise AssertionError("parent-cache quarantine must precede provider calls")

        with mock.patch.object(MODULE, "validate_derivation_before_claim", return_value=None):
            code, checkpoint = MODULE.process(
                fixture["args"], fetcher=forbidden_provider,
                resolver_fetcher=forbidden_provider, sleeper=lambda _delay: None,
            )
        self.assertEqual(code, 3)
        self.assertEqual(checkpoint["status"], "quarantined")
        self.assertEqual(checkpoint["outcome"]["reason"], "valueerror")
        self.assertEqual(checkpoint["outcome"]["resume_validation_diagnostic"], {
            "version": 1, "phase": expected_phase, "code": expected_code,
        })
        self.assertEqual(
            checkpoint["generation_id"],
            MODULE.sha256_bytes(MODULE.canonical_json(checkpoint["generation_inputs"])),
        )
        self.assertEqual(checkpoint["observed_at"], fixture["resume_parent"]["observed_at"])
        self.assertEqual(checkpoint["last_observation"], fixture["resume_parent"]["last_observation"])
        self.assertEqual(checkpoint["observation_count"], fixture["resume_parent"]["observation_count"])
        self.assertEqual(fixture["admission"]["generation_id"], fixture["resume_parent"]["generation_id"])
        self.assertEqual(
            fixture["admission"]["observed_at"],
            fixture["envelope"]["original_observation"]["observed_at"],
        )
        self.assertEqual(
            fixture["envelope"]["original_observation"]["observation_count"],
            fixture["resume_parent"]["observation_count"],
        )
        self.assertEqual(
            fixture["admission"]["producer_run_id"],
            fixture["resume_parent"]["input_artifacts"][0]["run_id"],
        )
        self.assertEqual(
            fixture["admission"]["artifact_id"],
            fixture["resume_parent"]["input_artifacts"][0]["artifact_id"],
        )
        self.assertEqual(
            fixture["admission"]["refresh_evidence_sha256"],
            fixture["resume_parent"]["input_artifacts"][0]["evidence_sha256"],
        )
        self.assertEqual(fixture["ledger"]["admitted_observations"], [fixture["admission"]])
        self.assertEqual(checkpoint["attempts_consumed"], 0)
        self.assertEqual(checkpoint["attempts_by_id"], {})
        self.assertIsNone(checkpoint["request_reservation"])
        self.assertEqual(provider_calls, [])

        schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text())
        checkpoint_path = self.checkpoint_path(checkpoint)
        persisted_bytes = checkpoint_path.read_bytes()
        persisted = json.loads(persisted_bytes)
        self.assertEqual(persisted, checkpoint)
        self.assertIs(MODULE.verify_checkpoint(persisted, schema), persisted)
        self.assertEqual(checkpoint_path.read_bytes(), persisted_bytes)
        index_after = json.loads(index_path.read_text(encoding="utf-8"))
        self.assertEqual(index_after["detail_queue_cursor"], cursor_before)
        self.assertEqual(index_after["collector_handoff"], fixture["ledger"])
        return checkpoint

    def test_bound_source_identity_mismatch_is_typed_and_tampered_digest_is_unbound(self) -> None:
        def corrupt_source_and_guide(evidence: dict[str, Any]) -> None:
            evidence["records"][0]["source_sha256"] = "f" * 64
            evidence["records"][0]["guide_sha256"] = "f" * 64

        fixture = self._derivation_parent_fixture(resume_mutator=corrupt_source_and_guide)
        parent = fixture["resume_parent"]
        validator_args = {
            "checkpoint": parent,
            "state_dir": self.state_dir,
            "source_id": "data_go_kr",
            "checkpoint_schema": json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text()),
            "provider_index_sha256": parent["generation_inputs"]["adapter_revision"],
            "candidate_by_id": {"1": self.old_link, "2": self.new_link},
            "registered_hosts": {"api.example.gov"},
            "now": MODULE.parse_timestamp(self.now),
            "expected_owner_generation_id": parent["generation_id"],
            "reject_stale_source_or_guide_contract": True,
        }
        with self.assertRaises(MODULE.ResumeCacheValidationError) as caught:
            MODULE.validated_resume_records(fixture["resume_path"], **validator_args)
        self.assertEqual(caught.exception.diagnostic_code, "resume_enrichment_source_or_guide_identity_mismatch")

        tampered_dir = self.root / "tampered-parent-cache"
        tampered_dir.mkdir()
        tampered_path = tampered_dir / fixture["resume_path"].name
        tampered_path.write_bytes(fixture["resume_path"].read_bytes() + b" ")
        with self.assertRaises(MODULE.ResumeCacheValidationError) as unbound:
            MODULE.validated_resume_records(tampered_path, **validator_args)
        self.assertEqual(unbound.exception.diagnostic_code, "resume_artifact_unbound")
        self._assert_derivation_quarantine(
            fixture, expected_phase="resume_parent_cache",
            expected_code="resume_enrichment_source_or_guide_identity_mismatch",
        )

    def test_malformed_bound_canonical_outcome_persists_actual_canonical_cache_phase(self) -> None:
        def corrupt_outcome(evidence: dict[str, Any]) -> None:
            evidence["worker_outcomes"] = [{
                "api_key": {"provider": "data.go.kr", "id": "1"},
                "status": "retry",
                "source_sha256": MODULE.source_fingerprint(self.old_link),
                "guide_sha256": MODULE.guide_fingerprint(self.old_link),
                "failure_diagnostic": {"code": "unregistered-test-code"},
            }]

        fixture = self._derivation_parent_fixture(canonical_mutator=corrupt_outcome)
        parent = fixture["canonical_parent"]
        with self.assertRaises(MODULE.ResumeCacheValidationError) as caught:
            MODULE.validated_resume_records(
                fixture["canonical_path"],
                checkpoint=parent,
                state_dir=self.state_dir,
                source_id="data_go_kr",
                checkpoint_schema=json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text()),
                provider_index_sha256=parent["generation_inputs"]["adapter_revision"],
                candidate_by_id={"1": self.old_link, "2": self.new_link},
                registered_hosts={"api.example.gov"},
                now=MODULE.parse_timestamp(self.now),
                expected_owner_generation_id=parent["generation_id"],
                reject_stale_source_or_guide_contract=True,
            )
        self.assertEqual(caught.exception.diagnostic_code, "resume_worker_outcome_invalid")
        self.assertIsInstance(caught.exception.__cause__, ValueError)
        self._assert_derivation_quarantine(
            fixture, expected_phase="canonical_parent_cache",
            expected_code="resume_worker_outcome_invalid",
        )

    def test_valid_bound_parent_conflict_persists_actual_merge_phase(self) -> None:
        fixture = self._derivation_parent_fixture()
        resume_evidence = json.loads(fixture["resume_path"].read_text(encoding="utf-8"))
        canonical_evidence = json.loads(fixture["canonical_path"].read_text(encoding="utf-8"))
        self.assertEqual(len(resume_evidence["records"]), 1)
        self.assertEqual(len(canonical_evidence["records"]), 1)
        self.assertNotEqual(
            resume_evidence["records"][0]["operations"],
            canonical_evidence["records"][0]["operations"],
        )
        self._assert_derivation_quarantine(
            fixture, expected_phase="parent_cache_merge",
            expected_code="derivation_parent_enrichment_contribution_conflict",
        )

    def test_real_retention_planner_rejects_missing_admission_without_mutation(self) -> None:
        fixture = self._derivation_parent_fixture()
        index_path = self.state_dir / "sources/data_go_kr/index.json"
        generation_dir = self.state_dir / "sources/data_go_kr/generations"
        index_before = index_path.read_bytes()
        parent_ids = {
            fixture["resume_parent"]["generation_id"],
            fixture["canonical_parent"]["generation_id"],
        }
        parents_before = {
            generation_id: (generation_dir / f"{generation_id}.json").read_bytes()
            for generation_id in parent_ids
        }
        missing_ledger_index = json.loads(index_before)
        missing_ledger_index.pop("collector_handoff")

        with self.assertRaisesRegex(ValueError, "derivation_lineage_admission_ledger_missing"):
            MODULE.plan_generation_retention(
                missing_ledger_index, generation_dir, fixture["canonical_parent"],
            )

        self.assertEqual(index_path.read_bytes(), index_before)
        self.assertEqual(
            parents_before,
            {
                generation_id: (generation_dir / f"{generation_id}.json").read_bytes()
                for generation_id in parent_ids
            },
        )

    def test_ready_scoped_candidate_has_exact_composer_evidence_and_durable_artifact_digests(self) -> None:
        code, checkpoint = self.invoke()
        self.assertEqual(code, 0)
        self.assertEqual(checkpoint["status"], "ready")
        result = MODULE.processing_result(
            checkpoint, producer_run_id="101", processor_run_id="101", processor_artifact_run_id="101",
        )
        self.assertTrue(result["candidate_available"])
        self.assertFalse(result["processing_replay"])
        self.assertEqual(result["source_id"], "data_go_kr")
        self.assertEqual(result["producer_run_id"], "101")
        self.assertEqual(result["processor_run_id"], "101")
        result_path = self.output_dir / "upstream-catalogue-processing-result.json"
        self.assertEqual(json.loads(result_path.read_text()), result)
        result_digest_entry = next(entry for entry in checkpoint["output_digests"] if entry["path"] == result_path.name)
        self.assertEqual(result_digest_entry["sha256"], MODULE.file_sha256(result_path))
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual(set(evidence), {"schema_version", "original_candidate_sha256", "provider_index_sha256", "adapter_revision", "extractor_revision", "records", "worker_outcomes"})
        self.assertEqual([row["status"] for row in evidence["records"]], ["enriched"])
        self.assertEqual(evidence["worker_outcomes"], [])
        for row in evidence["records"]:
            self.assertEqual(set(row), {"api_key", "status", "source_sha256", "guide_sha256", "observed_guide_url", "observed_guide_url_sha256", "operations", "operations_sha256", "source_provenance"})
            expected_url = "https://www.data.go.kr/data/" + row["api_key"]["id"] + "/openapi.do"
            self.assertEqual(set(row["source_provenance"]), {"system", "page_url", "effective_url", "page_sha256", "observed_at"})
            self.assertEqual(row["source_provenance"]["page_url"], expected_url)
            self.assertEqual(row["source_provenance"]["effective_url"], expected_url)
            self.assertRegex(row["source_provenance"]["page_sha256"], r"^[a-f0-9]{64}$")
            self.assertIsNone(row["observed_guide_url"])
            self.assertIsNone(row["observed_guide_url_sha256"])
            self.assertIsNone(row["guide_sha256"])
            self.assertEqual(row["operations_sha256"], MODULE.sha256_bytes(MODULE.canonical_json(row["operations"])))
        self.assertEqual(evidence["records"][0]["operations"][0]["source"]["url"], "https://www.data.go.kr/data/2/openapi.do")
        self.assertEqual(checkpoint["output_artifact"]["name"], "upstream-catalogue-processing-101")
        self.assertIsNotNone(checkpoint["output_artifact"]["bundle_manifest_sha256"])
        self.assertEqual(checkpoint["attempts_consumed"], 1)
        self.assertTrue(self.checkpoint_path(checkpoint).exists())
        schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text())
        self.assertIs(MODULE.verify_checkpoint(checkpoint, schema), checkpoint)

    def test_fresh_observation_reuses_bound_detail_cache_without_refetching(self) -> None:
        calls = []
        fetch = lambda url, timeout: (calls.append(url) or self.successful_fetch(url, timeout))
        code, first = self.invoke(fetcher=fetch)
        self.assertEqual(code, 0)
        first_progress = first["last_progress_at"]
        resume_dir = self.root / "duplicate-resume"
        resume_dir.mkdir()
        resume = resume_dir / "upstream-catalogue-enrichment-evidence.json"
        resume.write_bytes((self.output_dir / resume.name).read_bytes())
        self.write_observation("2026-10-02T10:00:00Z")
        self.now = "2026-10-02T10:00:01Z"
        code, second = self.invoke(
            run_id="102", fetcher=fetch,
            **{"--resume-enrichment-evidence": resume},
        )
        self.assertEqual(code, 0)
        self.assertEqual(second["generation_id"], first["generation_id"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(second["last_observation"]["observed_at"], "2026-10-02T10:00:00Z")
        self.assertNotEqual(second["last_progress_at"], first_progress)
        self.assertNotEqual(second["last_heartbeat_at"], first["last_heartbeat_at"])
        self.assertEqual(second["observed_at"], first["observed_at"])
        self.assertEqual(second["observation_count"], 2)

    def test_exact_delivery_replay_updates_heartbeat_only(self) -> None:
        calls = []
        fetch = lambda url, timeout: (calls.append(url) or self.successful_fetch(url, timeout))
        code, first = self.invoke(fetcher=fetch)
        self.assertEqual(code, 0)
        self.now = "2026-10-02T10:00:00Z"
        code, replay = self.invoke(
            run_id="102", fetcher=fetch,
            **{"--producer-run-id": "101", "--processor-run-id": "102"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(replay["observation_count"], 1)
        self.assertEqual(replay["last_progress_at"], first["last_progress_at"])
        self.assertNotEqual(replay["last_heartbeat_at"], first["last_heartbeat_at"])
    def test_fixture_replay_does_not_claim_authenticated_exact_delivery(self) -> None:
        code, first = self.invoke()
        self.assertEqual(code, 0)
        prior_locator = copy.deepcopy(first["output_artifact"])
        shutil.rmtree(self.output_dir)
        replay_args = self.args(
            run_id="102",
            **{"--producer-run-id": "101", "--processor-run-id": "102"},
        )
        code, replay = MODULE.process(replay_args, fetcher=lambda *_args: self.fail("exact replay must not fetch"))
        self.assertEqual(code, 0)
        self.assertFalse(getattr(replay_args, "exact_delivery_replay", False))
        self.assertEqual(replay["status"], "ready")
        self.assertFalse(MODULE.processing_result(
            replay,
            producer_run_id="101",
            processor_run_id="102",
            processor_artifact_run_id="102",
        )["processing_replay"])
        self.assertEqual(replay["output_artifact"], prior_locator)
        self.assertFalse((self.output_dir / "upstream-catalogue-checkpoint-receipt.json").exists())
        self.assertFalse((self.output_dir / "composed-candidate.registry.json").exists())

    def test_authenticated_exact_replay_cli_emits_closed_durable_transition_receipt(self) -> None:
        enriched_row = self.real_link_row()
        unresolved_row = copy.deepcopy(enriched_row)
        unresolved_row["id"] = "3"
        unresolved_row["title"] = "Resolver-only LINK"
        unresolved_row["source"]["url"] = "https://www.data.go.kr/data/3/openapi.do"
        unresolved_row["source"]["raw"].update({
            "title": "Resolver-only LINK",
            "meta_url": "https://www.data.go.kr/data/3/openapi.do",
            "api_id": "3",
        })
        self.write_real_composer_inputs([], [enriched_row, unresolved_row], self.now)
        state_repo = self.root / "state-repo"
        state_dir = state_repo / ".datapan/upstream-catalogue-state"
        output_dir = self.root / "live-output"
        first_args = self.authenticated_live_args(
            processor_run_id="777-1", processor_artifact_run_id="777",
            state_dir=state_dir, output_dir=output_dir,
        )
        first_args.claim_only = True
        claim_code, claimed = MODULE.process(
            first_args, fetcher=lambda *_args: self.fail("claim must not call provider"),
            sleeper=lambda _delay: None, clock=lambda: MODULE.parse_timestamp(self.now),
        )
        self.assertEqual(claim_code, 0, claimed)
        enriched_page_bytes = (
            b'<a href="https://www.data.go.kr/guide/2.pdf">API Guide</a>'
            b'<a href="https://openapi.airport.co.kr/detail" onclick="fn_LinkApiRequest()">API</a>'
        )
        unresolved_page_bytes = (
            b'<button type="button" onclick="fn_goUrlLink(\'3\')">Open</button>'
            b'<input type="hidden" id="publicDataPk" value="3">'
            b'<input type="hidden" id="publicDataDetailPk" value="uddi:fixture-3">'
        )
        page_calls: list[str] = []

        def page_fetch(url: str, _timeout: float) -> Any:
            page_calls.append(url)
            page_bytes = enriched_page_bytes if "/2/" in url else unresolved_page_bytes
            return MODULE.DetailPageObservation(
                body=page_bytes.decode("utf-8"), page_bytes=page_bytes,
                page_url=url, effective_url=url,
                page_sha256=MODULE.sha256_bytes(page_bytes), observed_at=self.now,
            )

        resolver_bytes = json.dumps({
            "publicDataDetailPk": "uddi:fixture-3",
            "linkUrl": "https://openapi.airport.co.kr/catalogue/landing",
            "status": True,
        }, separators=(",", ":")).encode("utf-8")

        def resolver_fetch(url: str, _timeout: float) -> Any:
            return MODULE.LinkResolverObservation(
                body=resolver_bytes, request_url=url, effective_url=url, observed_at=self.now,
            )

        worker_args = copy.deepcopy(first_args)
        worker_args.claim_only = False
        worker_args.require_durable_reservation = True
        code, first = MODULE.process(
            worker_args, fetcher=page_fetch, resolver_fetcher=resolver_fetch,
            sleeper=lambda _delay: None,
            clock=lambda: MODULE.parse_timestamp(self.now),
        )
        self.assertEqual(code, 0, first)
        self.assertEqual(first["status"], "ready")
        self.assertEqual(first["outcome"]["composer_status"], "ready_scoped")
        self.assertEqual(first["outcome"]["detail_retry_count"], 0)
        unresolved_detail = next(row for row in first["detail_records"] if row["id"] == "3")
        self.assertEqual(unresolved_detail["status"], "quarantined")
        self.assertEqual(
            unresolved_detail["failure_diagnostic"]["contract_failure"],
            MODULE.contract_failure_value("no_reviewed_declaration"),
        )
        self.assertEqual(unresolved_detail["link_metadata"]["dataset_id"], "3")
        subprocess.run(["git", "init", "-b", "automation/upstream-catalogue-state", str(state_repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(state_repo), "config", "user.name", "fixture"], check=True)
        subprocess.run(["git", "-C", str(state_repo), "config", "user.email", "fixture@example.test"], check=True)
        subprocess.run(["git", "-C", str(state_repo), "add", ".datapan/upstream-catalogue-state"], check=True)
        subprocess.run(["git", "-C", str(state_repo), "commit", "-m", "seed terminal state"], check=True, capture_output=True)
        old_sha = subprocess.run(
            ["git", "-C", str(state_repo), "rev-parse", "HEAD"], check=True, text=True, capture_output=True,
        ).stdout.strip()
        prior = copy.deepcopy(first)
        prior_index = json.loads((state_dir / "sources/data_go_kr/index.json").read_text(encoding="utf-8"))
        prior_retry_state = copy.deepcopy(prior_index["detail_retry_state"])
        self.assertEqual(set(prior_retry_state), {"3"})
        self.assertEqual(
            prior_retry_state["3"]["failure_diagnostic"]["contract_failure"],
            MODULE.contract_failure_value("no_reviewed_declaration"),
        )

        # A ready generation with explicit detail work is not an exact replay.
        # Preserve this #746 distinction while the terminal ready/no-change
        # path below proves that retained quarantined diagnostics are replayed.
        ready_with_retry_dir = self.root / "ready-with-detail-retry"
        retry_generation_dir = ready_with_retry_dir / "sources/data_go_kr/generations"
        retry_generation_dir.mkdir(parents=True)
        ready_with_retry = copy.deepcopy(prior)
        ready_with_retry["outcome"]["detail_retry_count"] = 1
        MODULE.atomic_write_json(
            retry_generation_dir / f"{ready_with_retry['generation_id']}.json",
            MODULE.seal_checkpoint(ready_with_retry),
        )
        MODULE.atomic_write_json(ready_with_retry_dir / "sources/data_go_kr/index.json", prior_index)
        retry_output_dir = self.root / "ready-with-detail-retry-output"
        retry_args = self.authenticated_live_args(
            processor_run_id="787-1", processor_artifact_run_id="787",
            state_dir=ready_with_retry_dir, output_dir=retry_output_dir,
        )
        pages_before_retry = len(page_calls)
        retry_code, retried = MODULE.process(
            retry_args, fetcher=page_fetch, resolver_fetcher=resolver_fetch,
            sleeper=lambda _delay: None, clock=lambda: MODULE.parse_timestamp(self.now),
        )
        self.assertEqual(retry_code, 0, retried)
        self.assertGreater(len(page_calls), pages_before_retry)
        self.assertFalse(getattr(retry_args, "exact_delivery_replay", False))
        self.assertFalse((retry_output_dir / MODULE.REPLAY_PERSISTENCE_RECEIPT).exists())

        shutil.rmtree(output_dir)
        self.now = "2026-10-01T10:00:01Z"
        replay_args = self.authenticated_live_args(
            processor_run_id="888-2", processor_artifact_run_id="888",
            state_dir=state_dir, output_dir=output_dir, state_head_sha=old_sha,
        )
        (self.root / "sitecustomize.py").write_text(
            "import urllib.request\n"
            "def forbidden(*_args, **_kwargs): raise AssertionError('provider transport invoked during exact replay')\n"
            "urllib.request.build_opener = forbidden\n",
            encoding="utf-8",
        )
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), *self.namespace_argv(replay_args)],
            cwd=ROOT, text=True, capture_output=True,
            env={
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": str(self.root) + os.pathsep + os.environ.get("PYTHONPATH", ""),
            },
        )
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
        result = json.loads((output_dir / "upstream-catalogue-processing-result.json").read_text(encoding="utf-8"))
        checkpoint = json.loads((output_dir / "upstream-catalogue-checkpoint-receipt.json").read_text(encoding="utf-8"))
        receipt = json.loads((output_dir / MODULE.REPLAY_PERSISTENCE_RECEIPT).read_text(encoding="utf-8"))
        current_index = json.loads((state_dir / "sources/data_go_kr/index.json").read_text(encoding="utf-8"))
        schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text(encoding="utf-8"))
        self.assertIs(
            MODULE.verify_replay_persistence_receipt(
                receipt,
                prior_checkpoint=prior,
                current_checkpoint=checkpoint,
                prior_index=prior_index,
                current_index=current_index,
                result=result,
                state_head_sha=old_sha,
                checkpoint_schema=schema,
            ),
            receipt,
        )
        for field in (
            "observation_count", "observed_at", "last_observation", "generation_inputs",
            "attempts_consumed", "attempts_by_id", "detail_queue_cursor", "detail_records",
            "request_reservation", "lease", "fencing_token", "output_artifact", "output_digests",
        ):
            self.assertEqual(checkpoint[field], prior[field], field)
        self.assertEqual(current_index["detail_retry_state"], prior_retry_state)
        self.assertEqual(result["processor_run_id"], "888-2")
        self.assertEqual(result["processor_artifact_run_id"], "888")
        self.assertEqual(
            receipt["state_changes"],
            sorted([
                f"sources/data_go_kr/generations/{first['generation_id']}.json#/checkpoint_sha256",
                f"sources/data_go_kr/generations/{first['generation_id']}.json#/last_heartbeat_at",
                f"sources/data_go_kr/index.json#/generations/{first['generation_id']}/updated_at",
            ]),
        )
        self.assertFalse((output_dir / "composed-candidate.registry.json").exists())

        changed_budget = copy.deepcopy(checkpoint)
        changed_budget["attempts_consumed"] += 1
        MODULE.seal_checkpoint(changed_budget)
        with self.assertRaisesRegex(ValueError, "replay_checkpoint_immutable_field_changed"):
            MODULE.build_replay_persistence_receipt(
                prior_checkpoint=prior,
                current_checkpoint=changed_budget,
                prior_index=prior_index,
                current_index=current_index,
                result=result,
                state_head_sha=old_sha,
                checkpoint_schema=schema,
            )
        changed_index = copy.deepcopy(current_index)
        changed_index["detail_queue_cursor"] += 1
        with self.assertRaisesRegex(ValueError, "replay_generation_index_nonadmission_change"):
            MODULE.build_replay_persistence_receipt(
                prior_checkpoint=prior,
                current_checkpoint=checkpoint,
                prior_index=prior_index,
                current_index=changed_index,
                result=result,
                state_head_sha=old_sha,
                checkpoint_schema=schema,
            )
        changed_retry_index = copy.deepcopy(current_index)
        changed_retry_index["detail_retry_state"]["3"]["attempts"] += 1
        with self.assertRaisesRegex(ValueError, "replay_generation_index_nonadmission_change"):
            MODULE.build_replay_persistence_receipt(
                prior_checkpoint=prior,
                current_checkpoint=checkpoint,
                prior_index=prior_index,
                current_index=changed_retry_index,
                result=result,
                state_head_sha=old_sha,
                checkpoint_schema=schema,
            )
        changed_link_metadata = copy.deepcopy(checkpoint)
        changed_url = "https://openapi.airport.co.kr/changed"
        changed_detail = next(row for row in changed_link_metadata["detail_records"] if row["id"] == "3")
        changed_detail["link_metadata"]["resolver"]["resolved_url"] = changed_url
        changed_detail["link_metadata"]["resolver"]["resolved_url_sha256"] = MODULE.sha256_bytes(
            changed_url.encode("utf-8")
        )
        MODULE.seal_checkpoint(changed_link_metadata)
        with self.assertRaisesRegex(ValueError, "replay_checkpoint_immutable_field_changed"):
            MODULE.build_replay_persistence_receipt(
                prior_checkpoint=prior,
                current_checkpoint=changed_link_metadata,
                prior_index=prior_index,
                current_index=current_index,
                result=result,
                state_head_sha=old_sha,
                checkpoint_schema=schema,
            )
        malformed_subject_index = copy.deepcopy(prior_index)
        malformed_retry = malformed_subject_index["detail_retry_state"].pop("3")
        malformed_subject_index["detail_retry_state"]["15056854"] = malformed_retry
        malformed_subject_path = self.root / "malformed-subject-index.json"
        malformed_subject_path.write_text(json.dumps(malformed_subject_index), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "corrupt_detail_retry_state"):
            MODULE.source_retry_state(malformed_subject_path)
        wrong_attempt = copy.deepcopy(result)
        wrong_attempt["processor_run_id"] = "889-1"
        with self.assertRaisesRegex(ValueError, "replay_persistence_receipt_binding_mismatch"):
            MODULE.verify_replay_persistence_receipt(
                receipt,
                prior_checkpoint=prior,
                current_checkpoint=checkpoint,
                prior_index=prior_index,
                current_index=current_index,
                result=wrong_attempt,
                state_head_sha=old_sha,
                checkpoint_schema=schema,
            )
        forged_receipt = copy.deepcopy(receipt)
        forged_receipt["last_heartbeat_at"] = prior["last_heartbeat_at"]
        with self.assertRaisesRegex(ValueError, "replay_persistence_receipt_digest_invalid"):
            MODULE.verify_replay_persistence_receipt(
                forged_receipt,
                prior_checkpoint=prior,
                current_checkpoint=checkpoint,
                prior_index=prior_index,
                current_index=current_index,
                result=result,
                state_head_sha=old_sha,
                checkpoint_schema=schema,
            )
        prior_no_change = copy.deepcopy(prior)
        prior_no_change["status"] = "no-change"
        MODULE.seal_checkpoint(prior_no_change)
        current_no_change = copy.deepcopy(checkpoint)
        current_no_change["status"] = "no-change"
        MODULE.seal_checkpoint(current_no_change)
        prior_no_change_index = copy.deepcopy(prior_index)
        current_no_change_index = copy.deepcopy(current_index)
        for value in (prior_no_change_index, current_no_change_index):
            row = next(item for item in value["generations"] if item["generation_id"] == first["generation_id"])
            row["status"] = "no-change"
        no_change_receipt = MODULE.build_replay_persistence_receipt(
            prior_checkpoint=prior_no_change,
            current_checkpoint=current_no_change,
            prior_index=prior_no_change_index,
            current_index=current_no_change_index,
            result=result,
            state_head_sha=old_sha,
            checkpoint_schema=schema,
        )
        self.assertEqual(no_change_receipt["terminal_status"], "no-change")

        # The public receipt API intentionally supports checkpoint_schema=None.
        # Ordinary generation inputs therefore need their own strict value
        # validation after a caller recomputes both the generation and
        # checkpoint seals; stale hashes must not be the reason malformed
        # revision values are rejected.
        ordinary_template = {
            key: prior["generation_inputs"].get(key)
            for key in MODULE._GENERATION_IDENTITY_INPUT_KEYS
        }

        def ordinary_epoch_pair(
            baseline_sha256: Any,
        ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
            inputs = copy.deepcopy(ordinary_template)
            inputs["baseline_sha256"] = baseline_sha256
            inputs["observation_failure_sha256"] = None
            epoch_id = MODULE._object_sha256(inputs)
            epoch_prior = copy.deepcopy(prior)
            epoch_prior["generation_inputs"] = inputs
            epoch_prior["generation_id"] = epoch_id
            MODULE.seal_checkpoint(epoch_prior)
            epoch_current = copy.deepcopy(epoch_prior)
            epoch_current["last_heartbeat_at"] = MODULE.timestamp(
                MODULE.parse_timestamp(epoch_prior["last_heartbeat_at"]) + timedelta(seconds=1)
            )
            MODULE.seal_checkpoint(epoch_current)

            def rebind_index(value: dict[str, Any], checkpoint_value: dict[str, Any]) -> dict[str, Any]:
                rebound = copy.deepcopy(value)
                old_position = next(
                    position for position, row in enumerate(rebound["generations"])
                    if row["generation_id"] == prior["generation_id"]
                )
                rebound["generations"][old_position] = {
                    "generation_id": checkpoint_value["generation_id"],
                    "status": checkpoint_value["status"],
                    "checkpoint": f"{checkpoint_value['generation_id']}.json",
                    "updated_at": checkpoint_value["last_heartbeat_at"],
                    "candidate_sha256": checkpoint_value["generation_inputs"]["candidate_sha256"],
                }
                return rebound

            return (
                epoch_prior,
                epoch_current,
                rebind_index(prior_index, epoch_prior),
                rebind_index(current_index, epoch_current),
            )

        for baseline_sha256 in (None, "c" * 64):
            with self.subTest(checkpoint_schema_none_baseline=baseline_sha256):
                epoch_prior, epoch_current, epoch_prior_index, epoch_current_index = ordinary_epoch_pair(
                    baseline_sha256
                )
                epoch_kwargs = {
                    "prior_checkpoint": epoch_prior,
                    "current_checkpoint": epoch_current,
                    "prior_index": epoch_prior_index,
                    "current_index": epoch_current_index,
                    "result": result,
                    "state_head_sha": old_sha,
                    "checkpoint_schema": None,
                }
                epoch_receipt = MODULE.build_replay_persistence_receipt(**epoch_kwargs)
                self.assertIs(
                    MODULE.verify_replay_persistence_receipt(epoch_receipt, **epoch_kwargs),
                    epoch_receipt,
                )

        valid_none_epoch = ordinary_epoch_pair(None)
        valid_epoch_kwargs = {
            "prior_checkpoint": valid_none_epoch[0],
            "current_checkpoint": valid_none_epoch[1],
            "prior_index": valid_none_epoch[2],
            "current_index": valid_none_epoch[3],
            "result": result,
            "state_head_sha": old_sha,
            "checkpoint_schema": None,
        }
        valid_epoch_receipt = MODULE.build_replay_persistence_receipt(**valid_epoch_kwargs)
        for field, invalid_value in (("generator_revision", 17), ("baseline_sha256", True)):
            with self.subTest(checkpoint_schema_none_invalid_ordinary_value=field):
                bad_prior, _bad_current, _bad_prior_index, _bad_current_index = ordinary_epoch_pair(None)
                bad_inputs = copy.deepcopy(bad_prior["generation_inputs"])
                bad_inputs[field] = invalid_value
                bad_generation_id = MODULE._object_sha256(bad_inputs)
                bad_prior["generation_inputs"] = bad_inputs
                bad_prior["generation_id"] = bad_generation_id
                MODULE.seal_checkpoint(bad_prior)
                bad_current = copy.deepcopy(bad_prior)
                bad_current["last_heartbeat_at"] = MODULE.timestamp(
                    MODULE.parse_timestamp(bad_prior["last_heartbeat_at"]) + timedelta(seconds=1)
                )
                MODULE.seal_checkpoint(bad_current)
                bad_prior_index = copy.deepcopy(prior_index)
                bad_current_index = copy.deepcopy(current_index)
                for index_value, checkpoint_value in (
                    (bad_prior_index, bad_prior), (bad_current_index, bad_current),
                ):
                    old_position = next(
                        position for position, row in enumerate(index_value["generations"])
                        if row["generation_id"] == prior["generation_id"]
                    )
                    index_value["generations"][old_position] = {
                        "generation_id": checkpoint_value["generation_id"],
                        "status": checkpoint_value["status"],
                        "checkpoint": f"{checkpoint_value['generation_id']}.json",
                        "updated_at": checkpoint_value["last_heartbeat_at"],
                        "candidate_sha256": checkpoint_value["generation_inputs"]["candidate_sha256"],
                    }
                bad_kwargs = {
                    "prior_checkpoint": bad_prior,
                    "current_checkpoint": bad_current,
                    "prior_index": bad_prior_index,
                    "current_index": bad_current_index,
                    "result": result,
                    "state_head_sha": old_sha,
                    "checkpoint_schema": None,
                }
                with self.assertRaisesRegex(ValueError, "replay_ordinary_generation_inputs_invalid"):
                    MODULE.build_replay_persistence_receipt(**bad_kwargs)
                with self.assertRaisesRegex(ValueError, "replay_ordinary_generation_inputs_invalid"):
                    MODULE.verify_replay_persistence_receipt(valid_epoch_receipt, **bad_kwargs)

    def test_successful_observation_replay_requires_real_valid_producer_timestamp(self) -> None:
        code, checkpoint = self.invoke()
        self.assertEqual(code, 0)
        checkpoint_path = self.checkpoint_path(checkpoint)
        durable_before = checkpoint_path.read_bytes()
        base_evidence = json.loads(self.evidence_path.read_text(encoding="utf-8"))
        malformed_cases = [
            ("missing", None, "successful_producer_observation_timestamp_missing"),
            ("empty", "", "successful_producer_observation_timestamp_missing"),
            ("malformed", "not-a-timestamp", "producer_observation_timestamp_invalid"),
            ("future", "2026-10-01T10:06:00Z", "producer_observation_in_future"),
        ]

        for index, (label, observed_at, expected_error) in enumerate(malformed_cases, start=102):
            evidence = copy.deepcopy(base_evidence)
            if label == "missing":
                evidence.pop("observed_at")
            else:
                evidence["observed_at"] = observed_at
            self.evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
            with self.subTest(case=label), self.assertRaisesRegex(ValueError, expected_error):
                self.invoke(run_id=str(index))
            self.assertEqual(checkpoint_path.read_bytes(), durable_before)

    def test_policy_change_creates_new_generation_even_when_source_bytes_match(self) -> None:
        _, first = self.invoke()
        policy = json.loads(self.policy_path.read_text())
        policy["semantic_policy_revision"] = "changed"
        self.policy_path.write_text(json.dumps(policy), encoding="utf-8")
        self.now = "2026-10-02T10:00:00Z"
        _, second = self.invoke(run_id="102")
        self.assertNotEqual(first["generation_id"], second["generation_id"])
        self.assertEqual(first["generation_inputs"]["candidate_sha256"], second["generation_inputs"]["candidate_sha256"])

    def test_page_fetch_transport_failures_keep_phase_and_retry_state(self) -> None:
        cases = (
            ("timeout", lambda: TimeoutError("SECRET direct timeout"), "timeout"),
            ("wrapped_timeout", lambda: urllib.error.URLError(TimeoutError("SECRET wrapped timeout")), "timeout"),
            ("transport", lambda: urllib.error.URLError("SECRET transport failure"), "transport_error"),
        )
        for index, (label, make_error, code_name) in enumerate(cases):
            with self.subTest(case=label):
                shutil.rmtree(self.state_dir, ignore_errors=True)
                shutil.rmtree(self.output_dir, ignore_errors=True)
                self.now = f"2026-10-01T10:0{index}:00Z"
                self.write_observation(self.now)
                calls: list[tuple[str, float]] = []
                resolver_calls: list[str] = []
                expected_url = "https://www.data.go.kr/data/2/openapi.do"

                def fail(url: str, timeout: float) -> str:
                    calls.append((url, timeout))
                    raise make_error()

                args = self.args(
                    run_id=str(101 + index),
                    **{"--retries-per-detail": 1, "--max-attempts": 2, "--timeout": 20},
                )
                code, checkpoint = MODULE.process(
                    args,
                    fetcher=fail,
                    resolver_fetcher=lambda url, _timeout: resolver_calls.append(url),
                    sleeper=lambda _delay: None,
                )
                diagnostic = {"code": code_name, "phase": "page"}
                self.assertEqual(code, 2)
                self.assertEqual(checkpoint["status"], "retry")
                self.assertEqual(checkpoint["attempts_consumed"], 2)
                self.assertEqual(checkpoint["attempts_by_id"], {"2": 2})
                self.assertEqual(checkpoint["request_reservation"]["attempts_made"], 2)
                self.assertEqual(calls, [(expected_url, 20.0), (expected_url, 20.0)])
                self.assertEqual(resolver_calls, [])

                checkpoint_path = self.checkpoint_path(checkpoint)
                self.assertEqual(checkpoint["detail_records"][-1]["failure_diagnostic"], diagnostic)
                self.assertEqual(checkpoint["detail_records"][-1]["source_sha256"], MODULE.source_fingerprint(self.new_link))
                self.assertEqual(checkpoint["detail_records"][-1]["guide_sha256"], MODULE.guide_fingerprint(self.new_link))
                schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text())
                self.assertIs(MODULE.verify_checkpoint(checkpoint, schema), checkpoint)

                evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
                self.assertEqual(evidence["worker_outcomes"], [{
                    "api_key": {"provider": "data.go.kr", "id": "2"},
                    "status": "retry",
                    "source_sha256": MODULE.source_fingerprint(self.new_link),
                    "guide_sha256": MODULE.guide_fingerprint(self.new_link),
                    "failure_diagnostic": diagnostic,
                }])
                index_value = json.loads((self.state_dir / "sources/data_go_kr/index.json").read_text())
                retry_state = index_value["detail_retry_state"][MODULE.record_id(self.new_link)]
                self.assertEqual(retry_state["attempts"], 2)
                self.assertEqual(retry_state["source_sha256"], MODULE.source_fingerprint(self.new_link))
                self.assertEqual(retry_state["guide_sha256"], MODULE.guide_fingerprint(self.new_link))
                self.assertEqual(retry_state["failure_diagnostic"], diagnostic)
                self.assertEqual(checkpoint["outcome"]["detail_failure_counts"], {code_name: 1})
                self.assertEqual(checkpoint["outcome"]["detail_reason_unavailable_count"], 0)
                self.assertEqual(checkpoint["outcome"]["detail_unattempted_count"], 0)
                self.assertNotIn("SECRET", checkpoint_path.read_text() + json.dumps(evidence) + json.dumps(index_value))

    def test_malformed_observation_timestamp_keeps_retry_budget_and_status(self) -> None:
        expected_url = "https://www.data.go.kr/data/2/openapi.do"
        body = "<html>malformed timestamp fixture</html>"
        page_bytes = body.encode("utf-8")
        observation = MODULE.DetailPageObservation(
            body=body,
            page_url=expected_url,
            effective_url=expected_url,
            page_sha256=MODULE.sha256_bytes(page_bytes),
            observed_at="not-a-timestamp",
        )
        calls = []

        def malformed_observation(url: str, _timeout: float):
            calls.append(url)
            return observation

        code, checkpoint = self.invoke(
            fetcher=malformed_observation,
            **{"--retries-per-detail": 2, "--max-attempts": 3},
        )
        self.assertEqual(code, 2)
        self.assertEqual(len(calls), 3)
        self.assertEqual(checkpoint["attempts_consumed"], 3)
        self.assertEqual(checkpoint["status"], "retry")
        self.assertEqual(checkpoint["detail_records"][-1]["status"], "retry")
        self.assertEqual(
            checkpoint["detail_records"][-1]["failure_diagnostic"],
            {"code": "observation_mismatch"},
        )

    def test_provider_http_error_persists_only_fixed_status_code(self) -> None:
        def fail(_url: str, _timeout: float) -> str:
            raise urllib.error.HTTPError(
                "https://www.data.go.kr/data/2/openapi.do?token=SECRET", 503,
                "SECRET response text", {}, None,
            )

        code, checkpoint = self.invoke(fetcher=fail, **{"--retries-per-detail": 0, "--max-attempts": 1})
        self.assertEqual(code, 2)
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual(evidence["worker_outcomes"][0]["failure_diagnostic"], {
            "code": "provider_http_error", "http_status": 503,
        })
        self.assertEqual(checkpoint["detail_records"][-1]["failure_diagnostic"], {
            "code": "provider_http_error", "http_status": 503,
        })
        serialized = self.checkpoint_path(checkpoint).read_text() + json.dumps(evidence)
        self.assertNotIn("SECRET", serialized)
        self.assertNotIn("token=", serialized)

    def test_parser_failure_is_classified_at_parser_boundary_without_exception_text(self) -> None:
        with mock.patch.object(
            MODULE.DETAIL_HELPERS,
            "extract_link_detail_operation_urls",
            side_effect=ValueError("SECRET parser payload"),
        ):
            code, checkpoint = self.invoke(**{"--retries-per-detail": 0, "--max-attempts": 1})
        self.assertEqual(code, 2)
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual(evidence["worker_outcomes"][0]["failure_diagnostic"], {
            "code": "contract_or_parse_error",
        })
        serialized = self.checkpoint_path(checkpoint).read_text() + json.dumps(evidence)
        self.assertNotIn("SECRET", serialized)

    def test_failure_diagnostic_is_carried_then_cleared_by_success(self) -> None:
        calls = []

        def fail(url: str, timeout: float) -> str:
            calls.append(url)
            raise TimeoutError("secret timeout details")

        code, first = self.invoke(
            fetcher=fail, **{"--retries-per-detail": 1, "--max-attempts": 1},
        )
        self.assertEqual(code, 2)
        first_index = json.loads((self.state_dir / "sources/data_go_kr/index.json").read_text())
        identity = MODULE.record_id(self.new_link)
        self.assertEqual(first_index["detail_retry_state"][identity]["failure_diagnostic"], {
            "code": "timeout", "phase": "page",
        })

        code, second = self.invoke(
            run_id="102", fetcher=lambda url, timeout: (calls.append(url) or self.successful_fetch(url, timeout)),
            **{"--retries-per-detail": 1, "--max-attempts": 1},
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(second["detail_records"][-1]["status"], "enriched")
        self.assertNotIn("failure_diagnostic", second["detail_records"][-1])
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual(evidence["worker_outcomes"], [])
        second_index = json.loads((self.state_dir / "sources/data_go_kr/index.json").read_text())
        self.assertNotIn(identity, second_index["detail_retry_state"])
        self.assertNotIn("failure_diagnostic", json.dumps(second))

    def test_failure_diagnostic_survives_same_contract_new_generation_without_refetch(self) -> None:
        calls = []

        def fail(url: str, _timeout: float) -> str:
            calls.append(url)
            raise TimeoutError("first observed failure")

        code, first = self.invoke(
            fetcher=fail, **{"--retries-per-detail": 1, "--max-attempts": 1},
        )
        self.assertEqual(code, 2)
        policy = json.loads(self.policy_path.read_text(encoding="utf-8"))
        policy["semantic_policy_revision"] = "independent-policy-generation"
        self.policy_path.write_text(json.dumps(policy), encoding="utf-8")

        def unexpected_fetch(*_args):
            self.fail("exhausted retry must not issue another detail request")

        code, second = self.invoke(
            run_id="102", fetcher=unexpected_fetch,
            **{"--retries-per-detail": 0, "--max-attempts": 1},
        )
        self.assertEqual(code, 2)
        self.assertNotEqual(second["generation_id"], first["generation_id"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(second["attempts_consumed"], 0)
        self.assertEqual(second["detail_records"][-1]["status"], "quarantined")
        self.assertEqual(second["detail_records"][-1]["failure_diagnostic"], {
            "code": "timeout", "phase": "page",
        })
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual(evidence["worker_outcomes"][0]["failure_diagnostic"], {
            "code": "timeout", "phase": "page",
        })

    def test_legacy_phase_less_retry_diagnostic_remains_readable_without_rewrite(self) -> None:
        def fail(_url: str, _timeout: float) -> str:
            raise TimeoutError("historical timeout")

        code, first = self.invoke(fetcher=fail, **{"--retries-per-detail": 1, "--max-attempts": 1})
        self.assertEqual(code, 2)
        identity = MODULE.record_id(self.new_link)
        index_path = self.state_dir / "sources/data_go_kr/index.json"
        index_value = json.loads(index_path.read_text(encoding="utf-8"))
        index_value["detail_retry_state"][identity]["failure_diagnostic"] = {"code": "timeout"}
        legacy_retry_row = copy.deepcopy(index_value["detail_retry_state"][identity])
        index_path.write_text(json.dumps(index_value), encoding="utf-8")

        policy = json.loads(self.policy_path.read_text(encoding="utf-8"))
        policy["semantic_policy_revision"] = "legacy-phase-less-retry"
        self.policy_path.write_text(json.dumps(policy), encoding="utf-8")
        self.now = "2026-10-02T10:00:00Z"

        def unexpected_fetch(*_args):
            self.fail("unavailable historical retry must not issue another detail request")

        code, resumed = self.invoke(
            run_id="102", fetcher=unexpected_fetch,
            **{"--retries-per-detail": 0, "--max-attempts": 1},
        )
        self.assertEqual(code, 2)
        self.assertNotEqual(resumed["generation_id"], first["generation_id"])
        self.assertEqual(resumed["attempts_consumed"], 0)
        self.assertEqual(resumed["detail_records"][-1]["failure_diagnostic"], {"code": "timeout"})
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual(evidence["worker_outcomes"][0]["failure_diagnostic"], {"code": "timeout"})
        updated_index = json.loads(index_path.read_text(encoding="utf-8"))
        self.assertEqual(updated_index["detail_retry_state"][identity], legacy_retry_row)

    def test_checkpoint_and_retry_index_reject_malformed_diagnostics(self) -> None:
        code, checkpoint = self.invoke(
            fetcher=lambda *_: (_ for _ in ()).throw(TimeoutError("secret")),
            **{"--retries-per-detail": 0, "--max-attempts": 1},
        )
        self.assertEqual(code, 2)
        schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text())
        tampered = copy.deepcopy(checkpoint)
        tampered["detail_records"][0]["failure_diagnostic"]["raw_error"] = "secret"
        MODULE.seal_checkpoint(tampered)
        with self.assertRaises(jsonschema.ValidationError):
            MODULE.verify_checkpoint(tampered, schema)

        index = json.loads((self.state_dir / "sources/data_go_kr/index.json").read_text())
        retry_row = next(iter(index["detail_retry_state"].values()))
        retry_row["failure_diagnostic"] = {"code": "provider_http_error", "http_status": 503, "message": "secret"}
        path = self.root / "tampered-index.json"
        path.write_text(json.dumps(index), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "corrupt_detail_retry_state"):
            MODULE.source_retry_state(path)

    def test_failure_classifier_uses_fixed_types_not_exception_text_or_class_name(self) -> None:
        class SecretRuntimeFailure(RuntimeError):
            pass

        self.assertEqual(MODULE.classify_detail_exception(TimeoutError("SECRET URL")), {"code": "timeout"})
        self.assertEqual(MODULE.classify_detail_exception(urllib.error.URLError("SECRET URL")), {"code": "transport_error"})
        self.assertEqual(MODULE.classify_detail_exception(urllib.error.URLError(TimeoutError("SECRET URL"))), {"code": "timeout"})
        for status in (429, 503):
            error = urllib.error.HTTPError("https://public.example/path?token=SECRET", status, "SECRET body", {}, None)
            self.assertEqual(MODULE.classify_detail_exception(error), {
                "code": "provider_http_error", "http_status": status,
            })
        self.assertEqual(MODULE.classify_detail_exception(MODULE.DetailResponseBytesCapError("SECRET")), {"code": "response_bytes_cap"})
        self.assertEqual(MODULE.classify_detail_exception(MODULE.UnsafeDetailRedirectError("SECRET")), {"code": "unsafe_redirect"})
        self.assertEqual(MODULE.classify_detail_exception(SecretRuntimeFailure("SECRET")), {"code": "unexpected_error"})

    def test_retry_failure_diagnostic_is_dropped_when_source_fingerprint_changes(self) -> None:
        def fail(_url: str, _timeout: float) -> str:
            raise TimeoutError("old observed cause")

        code, original = self.invoke(fetcher=fail, **{"--retries-per-detail": 2, "--max-attempts": 1})
        self.assertEqual(code, 2)
        identity = MODULE.record_id(self.new_link)
        index_path = self.state_dir / "sources/data_go_kr/index.json"
        initial_index = json.loads(index_path.read_text())
        self.assertEqual(initial_index["detail_retry_state"][identity]["failure_diagnostic"], {
            "code": "timeout", "phase": "page",
        })

        candidate = json.loads(self.candidate_path.read_text())
        candidate[-1]["source"]["raw"]["title"] = "Changed source contract"
        self.candidate_path.write_text(json.dumps(candidate), encoding="utf-8")
        self.write_observation("2026-10-02T10:00:00Z")
        self.now = "2026-10-02T10:00:01Z"
        code, changed = self.invoke(
            run_id="102", fetcher=lambda *_: self.fail("claim only must not fetch"),
            **{"--claim-only": None, "--retries-per-detail": 2, "--max-attempts": 1},
        )
        self.assertEqual(code, 0)
        self.assertNotEqual(changed["generation_id"], original["generation_id"])
        changed_index = json.loads(index_path.read_text())
        self.assertNotIn("failure_diagnostic", changed_index["detail_retry_state"][identity])

    def test_retry_failure_diagnostic_is_dropped_at_new_observation_epoch(self) -> None:
        def fail(_url: str, _timeout: float) -> str:
            raise TimeoutError("old observation failure")

        code, first = self.invoke(fetcher=fail, **{"--retries-per-detail": 2, "--max-attempts": 1})
        self.assertEqual(code, 2)
        identity = MODULE.record_id(self.new_link)
        index_path = self.state_dir / "sources/data_go_kr/index.json"
        initial_index = json.loads(index_path.read_text())
        self.assertEqual(initial_index["detail_retry_state"][identity]["failure_diagnostic"], {
            "code": "timeout", "phase": "page",
        })

        self.write_observation("2026-10-22T10:00:00Z")
        self.now = "2026-10-22T10:00:01Z"
        code, next_claim = self.invoke(
            run_id="102", fetcher=lambda *_: self.fail("new epoch claim must not fetch"),
            **{"--claim-only": None, "--retries-per-detail": 2, "--max-attempts": 1},
        )
        self.assertEqual(code, 0)
        self.assertEqual(next_claim["generation_id"], first["generation_id"])
        self.assertIn(identity, next_claim["detail_retry_reset_ids"])
        updated_index = json.loads(index_path.read_text())
        self.assertNotIn("failure_diagnostic", updated_index["detail_retry_state"][identity])

    def test_unqueued_worker_rows_are_explicitly_retained_as_retry_outcomes(self) -> None:
        third = copy.deepcopy(self.new_link)
        third["id"] = "3"
        third["title"] = "Third detail"
        third["source"]["url"] = "https://www.data.go.kr/data/3/openapi.do"
        third["source"]["raw"]["meta_url"] = "https://www.data.go.kr/data/3/openapi.do"
        third["source"]["raw"]["api_id"] = "3"
        self.candidate_path.write_text(json.dumps([self.old_link, self.new_link, third]), encoding="utf-8")
        code, checkpoint = self.invoke(
            fetcher=lambda *_: (_ for _ in ()).throw(TimeoutError("fixture")),
            **{"--retries-per-detail": 0, "--max-attempts": 1, "--max-queue": 1},
        )
        self.assertEqual(code, 2)
        self.assertEqual(checkpoint["status"], "retry")
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual([row["api_key"]["id"] for row in evidence["worker_outcomes"]], ["2", "3"])
        self.assertEqual([row["status"] for row in evidence["worker_outcomes"]], ["retry", "retry"])
        self.assertEqual(
            [row["source_sha256"] for row in evidence["worker_outcomes"]],
            [MODULE.source_fingerprint(self.new_link), MODULE.source_fingerprint(third)],
        )

    def test_full_queue_diagnostics_count_observed_failures_and_unattempted_rows(self) -> None:
        rows = []
        for identity in range(1000, 1908):
            row = copy.deepcopy(self.new_link)
            row["id"] = str(identity)
            row["title"] = f"Queued detail {identity}"
            row["source"]["url"] = f"https://www.data.go.kr/data/{identity}/openapi.do"
            row["source"]["raw"]["api_id"] = str(identity)
            row["source"]["raw"]["meta_url"] = row["source"]["url"]
            rows.append(row)
        self.baseline_path.write_text("[]", encoding="utf-8")
        self.candidate_path.write_text(json.dumps(rows), encoding="utf-8")
        calls = []

        def fail(url: str, _timeout: float) -> str:
            calls.append(url)
            raise TimeoutError("SECRET detail response")

        code, checkpoint = self.invoke(
            fetcher=fail,
            **{"--retries-per-detail": 0, "--max-attempts": 24, "--max-queue": 48},
        )
        self.assertEqual(code, 2)
        self.assertEqual(len(calls), 24)
        self.assertEqual(checkpoint["attempts_consumed"], 24)
        self.assertEqual(checkpoint["request_reservation"]["attempts_made"], 24)
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual(evidence["records"], [])
        self.assertEqual(len(evidence["worker_outcomes"]), 908)
        self.assertEqual(
            sum("failure_diagnostic" in row for row in evidence["worker_outcomes"]), 24,
        )
        self.assertEqual(checkpoint["outcome"]["detail_failure_counts"], {"timeout": 24})
        self.assertEqual(checkpoint["outcome"]["detail_reason_unavailable_count"], 884)
        self.assertEqual(checkpoint["outcome"]["detail_unattempted_count"], 884)
        result = json.loads((self.output_dir / "upstream-catalogue-processing-result.json").read_text())
        self.assertEqual(result["detail_failure_counts"], {"timeout": 24})
        self.assertEqual(result["detail_reason_unavailable_count"], 884)
        self.assertEqual(result["detail_unattempted_count"], 884)
        self.assertNotIn("SECRET", json.dumps(evidence) + json.dumps(checkpoint) + json.dumps(result))

    def test_unavailable_diagnostic_aggregate_can_exceed_retry_state_capacity(self) -> None:
        rows = []
        for identity in range(20_000, 24_100):
            row = copy.deepcopy(self.new_link)
            row["id"] = str(identity)
            row["title"] = f"Large queued detail {identity}"
            row["source"]["url"] = f"https://www.data.go.kr/data/{identity}/openapi.do"
            row["source"]["raw"]["api_id"] = str(identity)
            row["source"]["raw"]["meta_url"] = row["source"]["url"]
            rows.append(row)
        self.baseline_path.write_text("[]", encoding="utf-8")
        self.candidate_path.write_text(json.dumps(rows), encoding="utf-8")
        calls = []

        def fail(url: str, _timeout: float) -> str:
            calls.append(url)
            raise TimeoutError("fixture")

        code, checkpoint = self.invoke(
            fetcher=fail,
            **{"--retries-per-detail": 0, "--max-attempts": 1, "--max-queue": 1},
        )
        self.assertEqual(code, 2)
        self.assertEqual(len(calls), 1)
        self.assertEqual(checkpoint["attempts_consumed"], 1)
        self.assertEqual(checkpoint["outcome"]["detail_failure_counts"], {"timeout": 1})
        self.assertEqual(checkpoint["outcome"]["detail_reason_unavailable_count"], 4099)
        self.assertEqual(checkpoint["outcome"]["detail_unattempted_count"], 4099)
        schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text())
        self.assertIs(MODULE.verify_checkpoint(checkpoint, schema), checkpoint)

    def test_new_generator_preserves_all_frozen_retry_attempts_across_recovery(self) -> None:
        from tests.test_recover_upstream_catalogue_failed_generation import RECOVERY, frozen_inputs

        values = frozen_inputs()
        durable_state, old_checkpoint, run, artifact, payload, current_run = values
        plan = RECOVERY.recover_failed_generation(
            durable_state, old_checkpoint, run, artifact, payload,
            RECOVERY.GENERATION_CHECKPOINT_SHA256, current_run,
            datetime(2026, 10, 3, 4, 0, tzinfo=timezone.utc),
        )
        terminal = MODULE.seal_checkpoint(plan.checkpoint)
        old_retry_state = copy.deepcopy(durable_state["index"]["detail_retry_state"])
        self.assertEqual(len(old_retry_state), 24)
        self.assertEqual({row["attempts"] for row in old_retry_state.values()}, {1})

        source_dir = self.state_dir / "sources/data_go_kr"
        generation_dir = source_dir / "generations"
        generation_dir.mkdir(parents=True)
        old_index = copy.deepcopy(durable_state["index"])
        old_index["generations"][0].update(
            status="quarantined", updated_at=terminal["last_heartbeat_at"],
        )
        (source_dir / "index.json").write_text(json.dumps(old_index), encoding="utf-8")
        (generation_dir / f"{terminal['generation_id']}.json").write_text(
            json.dumps(terminal), encoding="utf-8",
        )

        candidate_rows = []
        for identity in sorted(old_retry_state):
            url = f"https://www.data.go.kr/data/{identity}/openapi.do"
            candidate_rows.append({
                "id": identity,
                "provider": "data.go.kr",
                "type": "LINK",
                "title": f"Frozen retry {identity}",
                "operations": [],
                "source": {
                    "system": "data.go.kr",
                    "url": url,
                    "raw": {"type": "LINK", "api_type": "LINK", "api_id": identity, "meta_url": url},
                },
            })
        self.baseline_path.write_text("[]", encoding="utf-8")
        self.candidate_path.write_text(json.dumps(candidate_rows), encoding="utf-8")
        self.write_observation("2026-10-03T03:50:00Z")
        self.now = "2026-10-03T04:00:00Z"
        self.provider_index_path.write_text(json.dumps({"adapters": []}), encoding="utf-8")

        def frozen_source_fingerprint(row: dict) -> str:
            return old_retry_state[MODULE.record_id(row)]["source_sha256"]

        def frozen_guide_fingerprint(row: dict) -> str | None:
            return old_retry_state[MODULE.record_id(row)]["guide_sha256"]

        calls = []

        def fail_again(url: str, _timeout: float) -> str:
            calls.append(url)
            raise TimeoutError("frozen retry fixture")

        with (
            mock.patch.object(MODULE, "source_fingerprint", side_effect=frozen_source_fingerprint),
            mock.patch.object(MODULE, "guide_fingerprint", side_effect=frozen_guide_fingerprint),
        ):
            code, checkpoint = self.invoke(
                run_id="36646768289",
                fetcher=fail_again,
                **{
                    "--processor-run-id": "38000000000-1",
                    "--processor-artifact-run-id": "38000000000",
                    "--max-attempts": 24,
                    "--max-queue": 48,
                    "--retries-per-detail": 2,
                },
            )

        self.assertEqual(code, 2)
        self.assertEqual(len(calls), 24)
        self.assertNotEqual(checkpoint["generation_id"], RECOVERY.GENERATION_ID)
        self.assertEqual(checkpoint["generation_inputs"]["generator_revision"], MODULE.generator_revision())
        self.assertNotEqual(
            checkpoint["generation_inputs"]["generator_revision"],
            old_checkpoint["generation_inputs"]["generator_revision"],
        )
        self.assertEqual(checkpoint["attempts_consumed"], 24)
        self.assertEqual(checkpoint["detail_queue_cursor"], 12)
        ordered_identities = sorted(old_retry_state)
        expected_attempts = {
            identity: (3 if index < 12 else 1)
            for index, identity in enumerate(ordered_identities)
        }
        self.assertEqual(checkpoint["attempts_by_id"], expected_attempts)
        updated_index = json.loads((source_dir / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(set(updated_index["detail_retry_state"]), set(old_retry_state))
        for index, identity in enumerate(ordered_identities):
            previous = old_retry_state[identity]
            current = updated_index["detail_retry_state"][identity]
            self.assertEqual(current["attempts"], previous["attempts"] + (2 if index < 12 else 0), identity)
            self.assertEqual(current["source_sha256"], previous["source_sha256"], identity)
            self.assertEqual(current["guide_sha256"], previous["guide_sha256"], identity)

    def test_worker_scope_mismatch_seals_result_only_quarantine_marker(self) -> None:
        def fail(_url: str, _timeout: float) -> str:
            raise TimeoutError("fixture transient error")
        with mock.patch.dict(os.environ, {"TEST_OMIT_WORKER_OUTCOMES": "1"}):
            code, checkpoint = self.invoke(fetcher=fail, **{"--retries-per-detail": 0, "--max-attempts": 1})
        self.assertEqual(code, 3)
        self.assertEqual(checkpoint["status"], "quarantined")
        self.assertEqual(checkpoint["outcome"]["reason"], "composer_scope_omits_worker_outcomes")
        self.assertEqual([row["path"] for row in checkpoint["output_digests"]], ["upstream-catalogue-processing-result.json"])
        self.assertEqual(checkpoint["output_artifact"]["bundle_manifest_sha256"], MODULE.sha256_bytes(MODULE.canonical_json(checkpoint["output_digests"])))
        result = json.loads((self.output_dir / "upstream-catalogue-processing-result.json").read_text())
        self.assertFalse(result["candidate_available"])
        for name in ("composed-candidate.registry.json", "ready-scope.registry.json", "semantic-diff.json", "regeneration-queue.json", "quarantine.json", "composition-receipt.json", "upstream-catalogue-enrichment-evidence.json"):
            self.assertFalse((self.output_dir / name).exists())
        schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text())
        self.assertIs(MODULE.verify_checkpoint(checkpoint, schema), checkpoint)

    def test_claim_reserves_attempts_durably_before_any_detail_request(self) -> None:
        args = self.args(**{"--claim-only": None, "--max-attempts": 2, "--retries-per-detail": 2})
        code, claim = MODULE.process(args, fetcher=lambda *_: self.fail("claim made a network request"))
        self.assertEqual(code, 0)
        self.assertEqual(claim["outcome"]["reason"], "request_budget_reserved")
        self.assertEqual(claim["request_reservation"]["reserved_attempts"], 2)
        self.assertEqual(claim["attempts_consumed"], 2)
        self.assertEqual(claim["attempts_by_id"], {"2": 2})
        self.assertEqual(claim["request_reservation"]["owner_run_id"], "101")

        args.claim_only = False
        args.require_durable_reservation = True
        code, completed = MODULE.process(args, fetcher=self.successful_fetch, sleeper=lambda _delay: None)
        self.assertEqual(code, 0)
        self.assertEqual(completed["attempts_consumed"], 1)
        self.assertEqual(completed["output_artifact"]["run_id"], "101")

    def test_seoul_cancellation_after_page_keeps_reserved_budget_and_cas_replay_cannot_refund(self) -> None:
        subject = json.loads(HISTORICAL_REGISTRY.read_text(encoding="utf-8"))
        candidate = next(row for row in subject if row["id"] == "15056854")
        self.write_real_composer_inputs([], [candidate], self.now)
        self.provider_index_path.write_bytes((ROOT / "data/provider-index.json").read_bytes())
        helper = MODULE.SEOUL_DECLARATION
        detail_id = candidate["source"]["raw"]["id"]
        page_body = (
            "<button type=\"button\" onclick=\"fn_goUrlLink('15056854')\">Open</button>"
            "<input type=\"hidden\" id=\"publicDataPk\" value=\"15056854\">"
            f"<input type=\"hidden\" id=\"publicDataDetailPk\" value=\"{detail_id}\">"
        ).encode("utf-8")

        claim_args = self.args(run_id="101201", **{
            "--claim-only": None,
            "--max-attempts": 2,
            "--max-queue": 1,
            "--retries-per-detail": 2,
        })
        claim_code, claim = MODULE.process(
            claim_args,
            fetcher=lambda *_args: self.fail("claim must not call the provider"),
            resolver_fetcher=lambda *_args: self.fail("claim must not call the resolver"),
        )
        self.assertEqual(claim_code, 0, claim)
        self.assertEqual(claim["attempts_consumed"], 2)
        checkpoint_path = self.checkpoint_path(claim)

        class SimulatedCancellation(BaseException):
            pass

        page_calls: list[str] = []
        resolver_calls: list[str] = []

        def page_fetch(url: str, _timeout: float):
            page_calls.append(url)
            return MODULE.DetailPageObservation(
                body=page_body.decode("utf-8"), page_url=url, effective_url=url,
                page_sha256=MODULE.sha256_bytes(page_body), observed_at=self.now, page_bytes=page_body,
            )

        def cancel_after_resolver_dispatch(url: str, _timeout: float):
            self.assertEqual(url, helper.RESOLVER_URL)
            resolver_calls.append(url)
            raise SimulatedCancellation("cancel after both reserved calls were charged")

        worker_args = copy.deepcopy(claim_args)
        worker_args.claim_only = False
        worker_args.require_durable_reservation = True
        with self.assertRaises(SimulatedCancellation):
            MODULE.process(
                worker_args, fetcher=page_fetch, resolver_fetcher=cancel_after_resolver_dispatch,
                sleeper=lambda _delay: None,
            )
        self.assertEqual(len(page_calls), 1)
        self.assertEqual(resolver_calls, [helper.RESOLVER_URL])
        interrupted = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        self.assertEqual(interrupted["status"], "enriching")
        self.assertEqual(interrupted["request_reservation"]["attempts_made"], 2)
        self.assertEqual(interrupted["attempts_consumed"], 2)
        self.assertEqual(interrupted["attempts_by_id"], {"15056854": 2})

        # Once the lease expires, the same identity gets only its one remaining
        # lifetime slot. The cancelled worker cannot turn the two precharged
        # page/resolver attempts into a free replay.
        self.now = "2026-10-01T11:00:01Z"
        self.write_observation(self.now)
        replay_args = self.args(run_id="101202", **{
            "--claim-only": None,
            "--max-attempts": 2,
            "--max-queue": 1,
            "--retries-per-detail": 2,
        })
        replay_code, replay = MODULE.process(
            replay_args,
            fetcher=lambda *_args: self.fail("claim replay must not perform provider I/O"),
            resolver_fetcher=lambda *_args: self.fail("claim replay must not perform resolver I/O"),
        )
        self.assertEqual(replay_code, 0, replay)
        self.assertEqual(replay["attempts_by_id"], {"15056854": 3})
        self.assertEqual(replay["attempts_consumed"], 3)
        self.assertEqual(replay["request_reservation"]["reserved_attempts"], 1)
        self.assertEqual(replay["request_reservation"]["records"][0]["attempts_reserved"], 1)

    def test_distinct_processor_run_cannot_consume_another_runs_reservation(self) -> None:
        claim_args = self.args(**{"--claim-only": None, "--max-attempts": 1})
        _, claim = MODULE.process(claim_args)
        process_args = self.args(run_id="101", **{
            "--producer-run-id": "101", "--processor-run-id": "processor-2",
            "--require-durable-reservation": None,
        })
        code, conflict = MODULE.process(process_args)
        self.assertEqual(code, 2)
        self.assertEqual(conflict["outcome"]["reason"], "lease_conflict")
        self.assertEqual(claim["request_reservation"]["owner_run_id"], "101")

    def write_real_composer_inputs(
        self, baseline_rows, candidate_rows, observed_at: str, *, baseline_bytes: bytes | None = None,
    ) -> None:
        if baseline_bytes is None:
            baseline_bytes = json.dumps(baseline_rows, ensure_ascii=False, separators=(",", ":")).encode()
        candidate_bytes = json.dumps(candidate_rows, ensure_ascii=False, separators=(",", ":")).encode()
        self.baseline_path.write_bytes(baseline_bytes)
        self.candidate_path.write_bytes(candidate_bytes)
        baseline_by_id = {row["id"]: row for row in baseline_rows}
        candidate_by_id = {row["id"]: row for row in candidate_rows}
        added = [row for row in candidate_rows if row["id"] not in baseline_by_id]
        removed = [row for row in baseline_rows if row["id"] not in candidate_by_id]
        changed = []
        changed_fields = (
            "title", "provider", "organization", "source_category", "priority", "source_keywords",
            "search_terms", "operations", "smoke", "source", "description",
        )
        for identity in baseline_by_id.keys() & candidate_by_id.keys():
            old = baseline_by_id[identity]
            new = candidate_by_id[identity]
            fields = [field for field in changed_fields if old.get(field) != new.get(field)]
            if fields:
                item = {
                    "id": identity,
                    "fields": fields,
                    "old_digest": MODULE.sha256_bytes(MODULE.canonical_json(old)),
                    "new_digest": MODULE.sha256_bytes(MODULE.canonical_json(new)),
                }
                if "title" in fields:
                    item["old_title"] = old.get("title", "")
                    item["new_title"] = new.get("title", "")
                changed.append(item)
        summary = {
            "added": len(added), "removed": len(removed), "changed": len(changed),
            "stable": len(candidate_rows) - len(added) - len(changed),
        }
        diff = {
            "generated_at": observed_at, "provider": "data.go.kr",
            "old": self.baseline_path.name, "new": self.candidate_path.name,
            "limit": 0, "truncated": False,
            "counts": {"old": len(baseline_rows), "new": len(candidate_rows)},
            "summary": summary,
            "added": [{"id": row["id"], "title": row["title"], "provider": row["provider"], "operations_count": len(row["operations"])} for row in added],
            "removed": [{"id": row["id"], "title": row["title"], "provider": row["provider"], "operations_count": len(row["operations"])} for row in removed],
            "changed": changed,
        }
        diff_bytes = json.dumps(diff, ensure_ascii=False, separators=(",", ":")).encode()
        self.diff_path.write_bytes(diff_bytes)
        self.evidence_path.write_text(json.dumps({
            "schema_version": "datapan.upstream-refresh-evidence.v1", "observed_at": observed_at,
            "source_id": "data_go_kr", "owner": "test", "status": "material_change" if added or removed or changed else "no_change",
            "collection": {"attempted": True, "succeeded": True, "exit_code": 0, "error_class": None},
            "baseline": {"path": self.baseline_path.name, "bytes": len(baseline_bytes), "sha256": MODULE.sha256_bytes(baseline_bytes), "records": len(baseline_rows)},
            "snapshot": {"path": self.candidate_path.name, "bytes": len(candidate_bytes), "sha256": MODULE.sha256_bytes(candidate_bytes), "records": len(candidate_rows)},
            "diff": {"path": self.diff_path.name, "sha256": MODULE.sha256_bytes(diff_bytes), "summary": summary},
            "review": {"action": "review_catalog_drift" if added or removed or changed else "none", "work_key": "upstream-refresh:data_go_kr:0123456789abcdef"},
            "publication": {"automatic": False, "release_allowed": False, "required_gates": ["release_manifest_verification", "release_readiness", "consumer_compatibility"]},
        }), encoding="utf-8")
        self.policy_path.write_text(json.dumps({"sources": [{
            "source_id": "data_go_kr", "canonical_registry": "data/data-go-kr.registry.json",
            "importer": {"capability": "catalogue_import"}, "publication": {"automatic": False},
        }]}), encoding="utf-8")
        self.provider_index_path = ROOT / "data/provider-index.json"

    @staticmethod
    def real_link_row(request_count: int = 1) -> dict:
        return {
            "id": "2", "title": "Guide-less LINK", "provider": "data.go.kr", "priority": "medium", "operations": [],
            "source": {
                "system": "data.go.kr", "url": "https://www.data.go.kr/data/2/openapi.do",
                "raw": {"api_type": "LINK", "type": "LINK", "title": "Guide-less LINK", "meta_url": "https://www.data.go.kr/data/2/openapi.do", "request_cnt": request_count},
            },
        }

    @unittest.skipUnless(ACTUAL_COMPOSER.is_file(), "actual composer integration requires the reviewed #656 CLI")
    def test_real_composer_admits_missing_guide_from_verified_page_then_rebinds_cache(self) -> None:
        first_at = "2026-10-01T10:00:00Z"
        row = self.real_link_row()
        self.write_real_composer_inputs([], [row], first_at)
        args = self.args(run_id="101001", **{"--composer": ACTUAL_COMPOSER})
        args.fixture_composer = None
        args.allow_fixture_composer = False
        page_bytes = b'<a href="https://www.data.go.kr/guide/2.pdf">API Guide</a><a href="https://openapi.airport.co.kr/detail" onclick="fn_LinkApiRequest()">API</a>'
        observation = MODULE.DetailPageObservation(
            body=page_bytes.decode(), page_bytes=page_bytes,
            page_url="https://www.data.go.kr/data/2/openapi.do",
            effective_url="https://www.data.go.kr/data/2/openapi.do",
            page_sha256=MODULE.sha256_bytes(page_bytes), observed_at=first_at,
        )
        code, first = MODULE.process(args, fetcher=lambda _url, _timeout: observation, sleeper=lambda _delay: None)
        self.assertEqual(code, 0, first.get("outcome"))
        self.assertEqual(first["status"], "ready")
        receipt = json.loads((self.output_dir / "composition-receipt.json").read_text())
        self.assertEqual(receipt["status"], "ready_scoped")
        self.assertFalse(receipt["scope"]["full_scope_fresh"])
        composed = json.loads((self.output_dir / "composed-candidate.registry.json").read_text())
        self.assertEqual(len(composed), 1)
        self.assertEqual(composed[0]["source"]["raw"]["guide_url"], "https://www.data.go.kr/guide/2.pdf")
        enrichment_name = "upstream-catalogue-enrichment-evidence.json"
        resume_dir = self.root / "real-composer-resume"
        resume_dir.mkdir()
        resume = resume_dir / "upstream-catalogue-enrichment-evidence.json"
        resume.write_bytes((self.output_dir / enrichment_name).read_bytes())

        second_at = "2026-10-02T10:00:00Z"
        row2 = self.real_link_row(request_count=2)
        canonical_baseline = self.output_dir / "composed-candidate.registry.json"
        self.baseline_path.write_bytes(canonical_baseline.read_bytes())
        self.write_real_composer_inputs(composed, [row2], second_at)
        self.now = second_at
        second_args = self.args(run_id="102002", **{
            "--baseline": self.baseline_path, "--resume-enrichment-evidence": resume,
            "--composer": ACTUAL_COMPOSER,
        })
        second_args.fixture_composer = None
        second_args.allow_fixture_composer = False
        second_calls = []
        code, second = MODULE.process(
            second_args, fetcher=lambda url, timeout: (second_calls.append(url) or observation),
            sleeper=lambda _delay: None,
        )
        self.assertEqual(code, 0, second.get("outcome"))
        self.assertEqual(second["status"], "no-change")
        no_change_result = MODULE.processing_result(
            second, producer_run_id="102002", processor_run_id="102002", processor_artifact_run_id="102002",
        )
        self.assertFalse(no_change_result["candidate_available"])
        self.assertFalse(no_change_result["processing_replay"])
        self.assertEqual(second_calls, [])
        second_receipt = json.loads((self.output_dir / "composition-receipt.json").read_text())
        self.assertEqual(second_receipt["status"], "no_change")
        self.assertEqual(second["observation_count"], 1)
        rebound = json.loads((self.output_dir / enrichment_name).read_text())
        self.assertEqual(rebound["original_candidate_sha256"], MODULE.file_sha256(self.candidate_path))
        self.assertEqual(rebound["records"][0]["source_provenance"]["observed_at"], first_at)

    @unittest.skipUnless(ACTUAL_COMPOSER.is_file(), "bootstrap regression requires the reviewed #656 composer")
    def test_bootstrap_processor_resumes_old_producer_without_producer_code_or_schema(self) -> None:
        observed_at = "2026-10-03T10:00:00Z"
        self.write_real_composer_inputs([], [self.real_link_row()], observed_at)
        bootstrap = self.root / "bootstrap"
        bootstrap.symlink_to(ROOT, target_is_directory=True)
        producer = self.root / "datapan-registry"
        producer.mkdir()
        state_repo = self.root / "state-repo"

        data = producer / "data"
        data.mkdir()
        shutil.copy2(self.baseline_path, data / "data-go-kr.registry.json")
        shutil.copy2(self.provider_index_path, data / "provider-index.json")
        policy_dir = producer / "policy"
        policy_dir.mkdir()
        shutil.copy2(self.policy_path, policy_dir / "source-refresh.json")
        artifact_dir = producer / ".datapan/ci/upstream-refresh"
        artifact_dir.mkdir(parents=True)
        shutil.copy2(self.candidate_path, artifact_dir / "candidate.registry.json")
        shutil.copy2(self.diff_path, artifact_dir / "catalog-diff.json")
        shutil.copy2(self.evidence_path, artifact_dir / "upstream-refresh-evidence.json")

        self.assertFalse((producer / "scripts/process-upstream-catalogue-candidate.py").exists())
        self.assertFalse((producer / "scripts/compose-upstream-catalogue-candidate.py").exists())
        self.assertFalse((producer / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").exists())

        page_bytes = (
            b'<a href="https://www.data.go.kr/guide/2.pdf">API Guide</a>'
            b'<a href="https://openapi.airport.co.kr/detail" onclick="fn_LinkApiRequest()">API</a>'
        )
        (producer / "sitecustomize.py").write_text(
            "import datetime as _datetime\n"
            "import os\n"
            "_real_datetime = _datetime.datetime\n"
            "_frozen_now = _real_datetime.fromisoformat(os.environ['DATAPAN_TEST_FROZEN_NOW'].replace('Z', '+00:00'))\n"
            "class _FrozenDateTime(_real_datetime):\n"
            "    @classmethod\n"
            "    def now(cls, tz=None):\n"
            "        if tz is None: return _frozen_now.replace(tzinfo=None)\n"
            "        return _frozen_now.astimezone(tz)\n"
            "_datetime.datetime = _FrozenDateTime\n"
            "import urllib.request\n"
            "BODY = " + repr(page_bytes) + "\n"
            "class Response:\n"
            "    def __init__(self, request):\n"
            "        self.url = request.full_url\n"
            "        self.headers = {'Content-Length': str(len(BODY))}\n"
            "    def __enter__(self): return self\n"
            "    def __exit__(self, *_args): return False\n"
            "    def geturl(self): return self.url\n"
            "    def read(self, size=-1): return BODY[:size]\n"
            "class Opener:\n"
            "    def open(self, request, timeout): return Response(request)\n"
            "urllib.request.build_opener = lambda *_args, **_kwargs: Opener()\n",
            encoding="utf-8",
        )

        processor = "../bootstrap/scripts/process-upstream-catalogue-candidate.py"
        checkpoint_schema = "../bootstrap/schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json"
        composer = "../bootstrap/scripts/compose-upstream-catalogue-candidate.py"
        state_dir = "../state-repo/.datapan/upstream-catalogue-state"
        common = [
            "--baseline", "data/data-go-kr.registry.json",
            "--candidate", ".datapan/ci/upstream-refresh/candidate.registry.json",
            "--diff", ".datapan/ci/upstream-refresh/catalog-diff.json",
            "--refresh-evidence", ".datapan/ci/upstream-refresh/upstream-refresh-evidence.json",
            "--source-policy", "policy/source-refresh.json",
            "--provider-index", "data/provider-index.json",
            "--checkpoint-schema", checkpoint_schema,
            "--composer", composer,
            "--state-dir", state_dir,
            "--output-dir", ".datapan/ci/upstream-catalogue-processing",
            "--producer-run-id", "123456789",
            "--producer-run-url", "https://github.com/StatPan/datapan-registry/actions/runs/123456789",
            "--processor-run-id", "777-1",
            "--processor-artifact-run-id", "777",
            "--repository", "StatPan/datapan-registry",
            "--execution-mode", "fixture",
            "--artifact-name", "upstream-catalog-refresh-123456789",
            "--input-artifact-id", "654321",
            "--artifact-expires-at", "2099-03-04T05:06:07Z",
            "--output-artifact-expires-at", "2099-03-04T05:06:07Z",
            "--max-attempts", "24", "--max-queue", "48", "--retries-per-detail", "2", "--timeout", "20",
            "--now", "2026-10-03T10:00:01Z",
        ]
        env = {
            **os.environ,
            "PYTHONPATH": str(producer) + os.pathsep + os.environ.get("PYTHONPATH", ""),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

        def run_processor(
            *arguments: str, frozen_now: str = "2026-10-03T10:00:01Z",
        ) -> subprocess.CompletedProcess[str]:
            run_env = {**env, "DATAPAN_TEST_FROZEN_NOW": frozen_now}
            return subprocess.run(
                ["python3", processor, *arguments], cwd=producer, env=run_env,
                text=True, capture_output=True, check=False,
            )

        producer_inputs = (
            data / "data-go-kr.registry.json",
            data / "provider-index.json",
            policy_dir / "source-refresh.json",
            artifact_dir / "candidate.registry.json",
            artifact_dir / "catalog-diff.json",
            artifact_dir / "upstream-refresh-evidence.json",
        )
        input_digests = {path.name: MODULE.file_sha256(path) for path in producer_inputs}
        fixture_now = "2026-10-03T10:00:01Z"
        claim = run_processor(*common, "--claim-only", frozen_now=fixture_now)
        self.assertEqual(claim.returncode, 0, claim.stderr or claim.stdout)
        claim_result = json.loads(claim.stdout)
        generation_id = claim_result["generation_id"]
        self.assertRegex(generation_id, r"^[a-f0-9]{64}$")
        checkpoint_path = state_repo / ".datapan/upstream-catalogue-state/sources/data_go_kr/generations" / f"{generation_id}.json"
        reserved = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        self.assertEqual(reserved["request_reservation"]["owner_run_id"], "777-1")

        worker = run_processor(*common, "--require-durable-reservation", frozen_now=fixture_now)
        self.assertEqual(worker.returncode, 0, worker.stderr or worker.stdout)
        completed = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        self.assertEqual(completed["status"], "ready")
        enrichment = json.loads(
            (producer / ".datapan/ci/upstream-catalogue-processing/upstream-catalogue-enrichment-evidence.json").read_text(encoding="utf-8")
        )
        self.assertEqual(enrichment["records"][0]["source_provenance"]["observed_at"], fixture_now)
        self.assertEqual(
            {path.name: MODULE.file_sha256(path) for path in producer_inputs},
            input_digests,
            "processor must leave the immutable producer baseline, policy, adapter and artifact bytes untouched",
        )

        generation_inputs = completed["generation_inputs"]
        self.assertEqual(generation_inputs["baseline_sha256"], input_digests["data-go-kr.registry.json"])
        self.assertEqual(generation_inputs["policy_sha256"], input_digests["source-refresh.json"])
        self.assertEqual(generation_inputs["adapter_revision"], input_digests["provider-index.json"])
        self.assertEqual(
            generation_inputs["generator_revision"],
            MODULE.generator_revision(),
        )
        self.assertEqual(
            generation_inputs["extractor_revision"],
            MODULE.file_sha256(bootstrap / "scripts/generate-batch-link-detail-registry-patches.py"),
        )
        composition = json.loads(
            (producer / ".datapan/ci/upstream-catalogue-processing/composition-receipt.json").read_text(encoding="utf-8")
        )
        self.assertEqual(composition["input_digests"]["composer"]["sha256"], MODULE.file_sha256(bootstrap / "scripts/compose-upstream-catalogue-candidate.py"))
        self.assertEqual(composition["input_digests"]["baseline"]["sha256"], input_digests["data-go-kr.registry.json"])
        self.assertEqual(composition["input_digests"]["source_policy"]["sha256"], input_digests["source-refresh.json"])
        self.assertEqual(composition["input_digests"]["provider_index"]["sha256"], input_digests["provider-index.json"])

        bind = run_processor(
            "--source", "data_go_kr", "--state-dir", state_dir,
            "--checkpoint-schema", checkpoint_schema,
            "--processor-run-id", "777-1", "--processor-artifact-run-id", "777",
            "--bind-output-artifact-id", "998877",
            "--bind-output-artifact-expires-at", "2099-03-04T05:06:07Z",
            "--bind-generation-id", generation_id,
        )
        self.assertEqual(bind.returncode, 0, bind.stderr or bind.stdout)
        bound = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        self.assertEqual(bound["output_artifact"]["artifact_id"], "998877")

    @unittest.skipUnless(ACTUAL_COMPOSER.is_file(), "observation boundary regression requires the reviewed #656 composer")
    def test_detail_observation_future_tolerance_accepts_exact_boundary_and_rejects_beyond(self) -> None:
        evaluation_now = MODULE.parse_timestamp("2026-10-03T10:00:01Z")
        self.now = "2026-10-03T10:00:01Z"
        self.write_real_composer_inputs([], [self.real_link_row()], self.now)
        page_bytes = (
            b'<a href="https://www.data.go.kr/guide/2.pdf">API Guide</a>'
            b'<a href="https://openapi.airport.co.kr/detail" onclick="fn_LinkApiRequest()">API</a>'
        )

        cases = (
            ("past", -timedelta(seconds=1), 0),
            ("current", timedelta(0), 0),
            ("exact-boundary", timedelta(minutes=5), 0),
            ("beyond-boundary", timedelta(minutes=5, seconds=1), 2),
        )
        for index, (name, offset, expected_code) in enumerate(cases, start=1):
            with self.subTest(observation=name):
                observed_at = MODULE.timestamp(evaluation_now + offset)
                observation = MODULE.DetailPageObservation(
                    body=page_bytes.decode("utf-8"), page_bytes=page_bytes,
                    page_url="https://www.data.go.kr/data/2/openapi.do",
                    effective_url="https://www.data.go.kr/data/2/openapi.do",
                    page_sha256=MODULE.sha256_bytes(page_bytes), observed_at=observed_at,
                )
                output_dir = self.root / f"boundary-output-{name}"
                state_dir = self.root / f"boundary-state-{name}"
                args = self.args(run_id=f"696000{index}", **{
                    "--composer": ACTUAL_COMPOSER,
                    "--state-dir": state_dir,
                    "--output-dir": output_dir,
                })
                args.fixture_composer = None
                args.allow_fixture_composer = False
                code, checkpoint = MODULE.process(
                    args, fetcher=lambda _url, _timeout: observation,
                    sleeper=lambda _delay: None, clock=lambda: evaluation_now,
                )
                self.assertEqual(code, expected_code, checkpoint.get("outcome"))
                if expected_code == 0:
                    self.assertEqual(checkpoint["status"], "ready")
                    enrichment = json.loads(
                        (output_dir / "upstream-catalogue-enrichment-evidence.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(enrichment["records"][0]["source_provenance"]["observed_at"], observed_at)
                else:
                    result = json.loads(
                        (output_dir / "upstream-catalogue-processing-result.json").read_text(encoding="utf-8")
                    )
                    self.assertFalse(result["candidate_available"])
                    self.assertEqual(result["reason"], "pending_detail_or_no_safe_change")
                    self.assertEqual(checkpoint["attempts_consumed"], 1)

    @unittest.skipUnless(ACTUAL_COMPOSER.is_file(), "actual composer integration requires the reviewed #656 CLI")
    def test_real_composer_keeps_failed_link_pending_while_admitting_safe_rest_addition(self) -> None:
        observed_at = "2026-10-01T10:00:00Z"
        link = self.real_link_row()
        rest = {
            "id": "11", "title": "Safe REST addition", "provider": "data.go.kr", "priority": "medium", "operations": [],
            "source": {"system": "data.go.kr", "url": "https://www.data.go.kr/data/11/openapi.do", "raw": {"api_type": "REST", "type": "REST", "title": "Safe REST addition", "meta_url": "https://www.data.go.kr/data/11/openapi.do"}},
        }
        self.write_real_composer_inputs([], [link, rest], observed_at)
        args = self.args(run_id="101001", **{"--composer": ACTUAL_COMPOSER})
        args.fixture_composer = None
        args.allow_fixture_composer = False
        wrong_page_bytes = b'<a href="https://openapi.airport.co.kr/detail" onclick="fn_LinkApiRequest()">API</a>'
        wrong_observation = MODULE.DetailPageObservation(
            body=wrong_page_bytes.decode(), page_bytes=wrong_page_bytes,
            page_url="https://www.data.go.kr/data/2/openapi.do",
            effective_url="https://www.data.go.kr/data/3/openapi.do",
            page_sha256=MODULE.sha256_bytes(wrong_page_bytes), observed_at=observed_at,
        )
        code, checkpoint = MODULE.process(args, fetcher=lambda _url, _timeout: wrong_observation, sleeper=lambda _delay: None)
        self.assertEqual(code, 0, checkpoint.get("outcome"))
        self.assertEqual(checkpoint["status"], "ready")
        self.assertEqual(checkpoint["outcome"]["pending_count"], 1)
        ready_result = MODULE.processing_result(
            checkpoint, producer_run_id="101001", processor_run_id="101001", processor_artifact_run_id="101001",
        )
        self.assertTrue(ready_result["candidate_available"])
        receipt = json.loads((self.output_dir / "composition-receipt.json").read_text())
        self.assertEqual(receipt["status"], "ready_scoped")
        self.assertEqual(receipt["scope"]["quarantined_api_keys"], [{"provider": "data.go.kr", "id": "2"}])
        self.assertEqual(receipt["scope"]["applied_api_keys"], [{"provider": "data.go.kr", "id": "11"}])
        ready = json.loads((self.output_dir / "ready-scope.registry.json").read_text())
        self.assertEqual([row["id"] for row in ready], ["11"])

    @unittest.skipUnless(ACTUAL_COMPOSER.is_file(), "actual composer integration requires the reviewed #656 CLI")
    def test_real_composer_ready_scoped_pending_link_continues_on_same_producer_delivery(self) -> None:
        observed_at = "2026-10-01T10:00:00Z"
        link = self.real_link_row()
        rest = {
            "id": "11", "title": "Safe REST addition", "provider": "data.go.kr", "priority": "medium", "operations": [],
            "source": {"system": "data.go.kr", "url": "https://www.data.go.kr/data/11/openapi.do", "raw": {"api_type": "REST", "type": "REST", "title": "Safe REST addition", "meta_url": "https://www.data.go.kr/data/11/openapi.do"}},
        }
        self.write_real_composer_inputs([], [link, rest], observed_at)
        first_args = self.args(run_id="101101", **{
            "--composer": ACTUAL_COMPOSER,
            "--max-attempts": 1, "--retries-per-detail": 2,
        })
        first_args.fixture_composer = None
        first_args.allow_fixture_composer = False
        calls = []
        def fail_link(url: str, timeout: float):
            calls.append(url)
            raise TimeoutError("temporarily unavailable")
        code, first = MODULE.process(first_args, fetcher=fail_link, sleeper=lambda _delay: None)
        self.assertEqual(code, 0, first.get("outcome"))
        self.assertEqual(first["status"], "ready")
        self.assertEqual(first["outcome"]["detail_retry_count"], 1)
        self.assertEqual(first["outcome"]["pending_count"], 1)
        self.assertEqual(first["detail_records"][-1]["failure_diagnostic"], {
            "code": "timeout", "phase": "page",
        })
        first_enrichment = json.loads(
            (self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text()
        )
        self.assertEqual(first_enrichment["worker_outcomes"][0]["failure_diagnostic"], {
            "code": "timeout", "phase": "page",
        })
        self.assertEqual(json.loads((self.output_dir / "ready-scope.registry.json").read_text())[0]["id"], "11")

        self.now = "2026-10-01T11:00:00Z"
        second_args = self.args(run_id="101102", **{
            "--producer-run-id": "101101", "--processor-run-id": "101102",
            "--producer-run-url": "https://github.com/StatPan/datapan-registry/actions/runs/101101",
            "--composer": ACTUAL_COMPOSER,
            "--max-attempts": 1, "--retries-per-detail": 2,
        })
        second_args.fixture_composer = None
        second_args.allow_fixture_composer = False
        valid_page = '<a href="https://www.data.go.kr/guide/2.pdf">API Guide</a><a href="https://openapi.airport.co.kr/detail" onclick="fn_LinkApiRequest()">API</a>'
        code, second = MODULE.process(second_args, fetcher=lambda _url, _timeout: valid_page, sleeper=lambda _delay: None)
        self.assertEqual(code, 0, second.get("outcome"))
        self.assertEqual(second["generation_id"], first["generation_id"])
        self.assertEqual(second["status"], "ready")
        self.assertEqual(second["outcome"]["detail_retry_count"], 0)
        self.assertEqual(second["observation_count"], 1)
        self.assertEqual(calls, ["https://www.data.go.kr/data/2/openapi.do"])
        second_receipt = json.loads((self.output_dir / "composition-receipt.json").read_text())
        self.assertEqual(second_receipt["status"], "ready_scoped")
        self.assertEqual(second_receipt["scope"]["quarantined_api_keys"], [])

    def test_output_artifact_retention_is_independent_of_input_expiry(self) -> None:
        output_expiry = "2026-10-31T10:00:00Z"
        code, checkpoint = self.invoke(**{
            "--artifact-expires-at": "2026-10-02T10:00:00Z",
            "--output-artifact-expires-at": output_expiry,
        })
        self.assertEqual(code, 0)
        self.assertEqual(checkpoint["input_artifacts"][0]["expires_at"], "2026-10-02T10:00:00Z")
        self.assertEqual(checkpoint["output_artifact"]["expires_at"], output_expiry)

    def test_output_artifact_must_expire_in_the_future(self) -> None:
        with self.assertRaisesRegex(ValueError, "output_artifact_expired"):
            self.invoke(**{"--output-artifact-expires-at": self.now})

    def test_request_bounds_cannot_be_overridden_above_policy_caps(self) -> None:
        for overrides in (
            {"--max-attempts": MODULE.DEFAULT_MAX_ATTEMPTS + 1},
            {"--max-queue": MODULE.DEFAULT_MAX_QUEUE + 1},
            {"--retries-per-detail": MODULE.DEFAULT_RETRIES_PER_DETAIL + 1},
            {"--timeout": 31},
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, "invalid_request_bounds"):
                MODULE.process(self.args(**overrides))

    def test_artifact_id_binding_requires_the_checkpoint_processor_identity(self) -> None:
        code, checkpoint = self.invoke(run_id="101", **{"--processor-artifact-run-id": "5001"})
        self.assertEqual(code, 0)
        schema = ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json"
        actual_expiry = "2099-03-04T05:06:07Z"
        with self.assertRaisesRegex(ValueError, "output_artifact_owner_mismatch"):
            MODULE.bind_output_artifact_id(
                self.state_dir, "data_go_kr", checkpoint["generation_id"], "artifact-77", schema,
                processor_run_id="stale-run", processor_artifact_run_id="5001",
                artifact_expires_at=actual_expiry,
            )
        MODULE.bind_output_artifact_id(
            self.state_dir, "data_go_kr", checkpoint["generation_id"], "artifact-77", schema,
            processor_run_id="101", processor_artifact_run_id="5001",
            artifact_expires_at=actual_expiry,
        )
        bound = json.loads(self.checkpoint_path(checkpoint).read_text())
        self.assertEqual(bound["output_artifact"]["artifact_id"], "artifact-77")
        self.assertEqual(bound["output_artifact"]["expires_at"], actual_expiry)

    def test_retry_restarts_from_checkpoint_attempt_count_with_same_retry_bounds(self) -> None:
        def fail(_url: str, _timeout: float) -> str:
            raise TimeoutError("offline")
        code, first = self.invoke(fetcher=fail, **{"--retries-per-detail": 2, "--max-attempts": 1})
        self.assertEqual(code, 2)
        self.assertEqual(first["attempts_consumed"], 1)
        self.write_observation("2026-10-02T10:00:00Z")
        self.now = "2026-10-02T10:00:01Z"
        code, resumed = self.invoke(run_id="102", **{"--retries-per-detail": 2, "--max-attempts": 1})
        self.assertEqual(code, 0)
        self.assertEqual(resumed["generation_id"], first["generation_id"])
        self.assertEqual(resumed["attempts_consumed"], 2)

    def test_retry_resumes_digest_bound_enrichment_without_refetching_successful_row(self) -> None:
        third = copy.deepcopy(self.new_link)
        third["id"] = "3"
        third["source"]["url"] = "https://www.data.go.kr/data/3/openapi.do"
        third["source"]["raw"]["api_id"] = "3"
        third["source"]["raw"]["meta_url"] = "https://www.data.go.kr/data/3/openapi.do"
        self.candidate_path.write_text(json.dumps([self.old_link, self.new_link, third]), encoding="utf-8")
        calls = []
        def first_fetch(url: str, timeout: float) -> str:
            calls.append(url)
            if url.endswith("/3/openapi.do"):
                raise TimeoutError("temporarily unavailable")
            return self.successful_fetch(url, timeout)
        code, first = self.invoke(fetcher=first_fetch, **{"--retries-per-detail": 2, "--max-attempts": 4})
        self.assertEqual(code, 2)
        self.assertEqual(first["status"], "retry")
        self.assertEqual(calls, [
            "https://www.data.go.kr/data/2/openapi.do",
            "https://www.data.go.kr/data/3/openapi.do",
        ])
        resume_dir = self.root / "resume"
        resume_dir.mkdir()
        resume = resume_dir / "upstream-catalogue-enrichment-evidence.json"
        resume.write_bytes((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_bytes())
        self.write_observation("2026-10-02T10:00:00Z")
        self.now = "2026-10-02T10:00:01Z"
        second_calls = []
        def second_fetch(url: str, timeout: float) -> str:
            second_calls.append(url)
            return self.successful_fetch(url, timeout)
        code, resumed = self.invoke(
            run_id="102", fetcher=second_fetch,
            **{"--retries-per-detail": 2, "--max-attempts": 2, "--resume-enrichment-evidence": resume},
        )
        self.assertEqual(code, 0)
        self.assertEqual(second_calls, ["https://www.data.go.kr/data/3/openapi.do"])
        self.assertEqual(resumed["attempts_consumed"], 3)
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual([row["api_key"]["id"] for row in evidence["records"]], ["2", "3"])

    def test_fair_cursor_advances_past_exhausted_prefix_across_counter_only_generations(self) -> None:
        rows = []
        for identity in ("2", "3", "4"):
            row = copy.deepcopy(self.new_link)
            row["id"] = identity
            row["source"]["url"] = f"https://www.data.go.kr/data/{identity}/openapi.do"
            row["source"]["raw"]["api_id"] = identity
            row["source"]["raw"]["meta_url"] = row["source"]["url"]
            rows.append(row)
        self.baseline_path.write_text("[]", encoding="utf-8")
        self.candidate_path.write_text(json.dumps(rows), encoding="utf-8")
        first_calls = []
        def first_fetch(url: str, _timeout: float) -> str:
            first_calls.append(url)
            raise TimeoutError("offline")
        code, first = self.invoke(fetcher=first_fetch, **{
            "--max-attempts": 2, "--max-queue": 2, "--retries-per-detail": 0,
        })
        self.assertEqual(code, 2)
        self.assertEqual(len(first_calls), 2)
        self.assertEqual(first["detail_queue_cursor"], 2)
        self.assertEqual(first["attempts_by_id"], {"2": 1, "3": 1})

        for row in rows:
            row["source"]["raw"]["request_cnt"] = 7
        self.candidate_path.write_text(json.dumps(rows), encoding="utf-8")
        self.write_observation("2026-10-02T10:00:00Z")
        self.now = "2026-10-02T10:00:01Z"
        later_calls = []
        def later_fetch(url: str, timeout: float) -> str:
            later_calls.append(url)
            return self.successful_fetch(url, timeout)
        code, second = self.invoke(run_id="102", fetcher=later_fetch, **{
            "--max-attempts": 2, "--max-queue": 2, "--retries-per-detail": 0,
        })
        self.assertEqual(code, 2)
        self.assertEqual(later_calls, ["https://www.data.go.kr/data/4/openapi.do"])
        statuses = {row["id"]: row["status"] for row in second["detail_records"]}
        self.assertEqual(statuses, {"4": "enriched", "2": "quarantined", "3": "quarantined"})
        self.assertEqual(second["attempts_by_id"], {"2": 1, "3": 1})

    def test_large_queue_resumes_after_first_bounded_chunk_without_restarting_prefix(self) -> None:
        rows = []
        for identity in range(200, 245):
            row = copy.deepcopy(self.new_link)
            row["id"] = str(identity)
            row["source"]["url"] = f"https://www.data.go.kr/data/{identity}/openapi.do"
            row["source"]["raw"]["api_id"] = str(identity)
            row["source"]["raw"]["meta_url"] = row["source"]["url"]
            rows.append(row)
        self.baseline_path.write_text("[]", encoding="utf-8")
        self.candidate_path.write_text(json.dumps(rows), encoding="utf-8")
        first_calls = []
        code, first = self.invoke(
            fetcher=lambda url, timeout: (first_calls.append(url) or self.successful_fetch(url, timeout)),
            **{"--max-attempts": 24, "--max-queue": 48, "--retries-per-detail": 0},
        )
        self.assertEqual(code, 2)
        self.assertEqual(len(first_calls), 24)
        self.assertEqual(first["attempts_this_invocation"] if "attempts_this_invocation" in first else first["outcome"]["attempts_this_invocation"], 24)
        self.assertEqual(first["detail_queue_cursor"], 24)

        resume_dir = self.root / "large-queue-resume"
        resume_dir.mkdir()
        resume = resume_dir / "upstream-catalogue-enrichment-evidence.json"
        resume.write_bytes((self.output_dir / resume.name).read_bytes())
        for row in rows:
            row["source"]["raw"]["request_cnt"] = 8
        self.candidate_path.write_text(json.dumps(rows), encoding="utf-8")
        self.write_observation("2026-10-02T10:00:00Z")
        self.now = "2026-10-02T10:00:01Z"
        second_calls = []
        code, second = self.invoke(
            run_id="102", fetcher=lambda url, timeout: (second_calls.append(url) or self.successful_fetch(url, timeout)),
            **{
                "--max-attempts": 24, "--max-queue": 48, "--retries-per-detail": 0,
                "--resume-enrichment-evidence": resume,
            },
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(second_calls), 21)
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        self.assertEqual({row["api_key"]["id"] for row in evidence["records"]}, {str(value) for value in range(200, 245)})
        self.assertEqual(second["attempts_this_invocation"] if "attempts_this_invocation" in second else second["outcome"]["attempts_this_invocation"], 21)

    def test_stale_failed_detail_epoch_reopens_only_on_new_source_observation(self) -> None:
        self.baseline_path.write_text("[]", encoding="utf-8")
        self.candidate_path.write_text(json.dumps([self.new_link]), encoding="utf-8")
        calls = []
        def fail(url: str, _timeout: float) -> str:
            calls.append(url)
            raise TimeoutError("offline")
        code, first = self.invoke(fetcher=fail, **{"--max-attempts": 1, "--retries-per-detail": 0})
        self.assertEqual(code, 2)
        self.assertEqual(calls, ["https://www.data.go.kr/data/2/openapi.do"])
        self.assertEqual(first["attempts_by_id"], {"2": 1})

        self.write_observation("2026-10-08T10:00:00Z")
        self.now = "2026-10-08T10:00:01Z"
        calls.clear()
        code, second = self.invoke(run_id="102", fetcher=self.successful_fetch, **{
            "--max-attempts": 1, "--retries-per-detail": 0,
        })
        self.assertEqual(code, 2)
        self.assertEqual(calls, [])
        self.assertEqual(second["attempts_by_id"], {"2": 1})

        self.write_observation("2026-10-23T10:00:00Z")
        self.now = "2026-10-23T10:00:01Z"
        calls.clear()
        code, third = self.invoke(run_id="103", fetcher=lambda url, timeout: (calls.append(url) or self.successful_fetch(url, timeout)), **{
            "--max-attempts": 1, "--retries-per-detail": 0,
        })
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["https://www.data.go.kr/data/2/openapi.do"])
        self.assertEqual(third["attempts_by_id"], {})
        self.assertEqual(third["attempts_consumed"], 2)

    def test_successful_detail_can_refresh_in_four_ttl_epochs_without_retry_cap_lockout(self) -> None:
        self.baseline_path.write_text("[]", encoding="utf-8")
        self.candidate_path.write_text(json.dumps([self.new_link]), encoding="utf-8")
        first_day = datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc)
        total_calls = []
        current_resume = None
        checkpoints = []
        for sequence in range(4):
            observed = first_day + timedelta(days=22 * sequence)
            observed_text = observed.isoformat().replace("+00:00", "Z")
            run_id = str(101 + sequence)
            self.write_observation(observed_text)
            self.now = (observed + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
            options = {"--max-attempts": 1, "--retries-per-detail": 2}
            if current_resume is not None:
                options["--resume-enrichment-evidence"] = current_resume
            code, checkpoint = self.invoke(
                run_id=run_id,
                fetcher=lambda url, timeout: (total_calls.append(url) or self.successful_fetch(url, timeout)),
                **options,
            )
            self.assertEqual(code, 0, checkpoint.get("outcome"))
            checkpoints.append(checkpoint)
            resume_dir = self.root / f"ttl-resume-{sequence}"
            resume_dir.mkdir()
            current_resume = resume_dir / "upstream-catalogue-enrichment-evidence.json"
            current_resume.write_bytes((self.output_dir / current_resume.name).read_bytes())
        self.assertEqual(len(total_calls), 4)
        self.assertEqual(checkpoints[-1]["attempts_consumed"], 4)
        self.assertEqual(checkpoints[-1]["attempts_by_id"], {})

    def test_lease_conflict_does_not_mutate_owner_and_expired_owner_is_fenced(self) -> None:
        checkpoint = {"lease": None, "fencing_token": 0}
        now = MODULE.parse_timestamp("2026-10-01T10:00:00Z")
        self.assertTrue(MODULE.acquire_lease(checkpoint, "run-a", now)[0])
        owner_snapshot = copy.deepcopy(checkpoint)
        self.assertEqual(MODULE.acquire_lease(checkpoint, "run-b", now), (False, "lease_conflict"))
        self.assertEqual(checkpoint, owner_snapshot)
        old_token = checkpoint["fencing_token"]
        with self.assertRaisesRegex(ValueError, "stale_lease"):
            MODULE.ensure_fence(checkpoint, "run-b", old_token, now)
        reclaimed, _ = MODULE.acquire_lease(checkpoint, "run-b", now + MODULE.dt.timedelta(seconds=MODULE.LEASE_SECONDS + 1))
        self.assertTrue(reclaimed)
        self.assertGreater(checkpoint["fencing_token"], old_token)

    def test_corrupt_checkpoint_is_quarantined_without_rewriting_the_bad_record(self) -> None:
        _, first = self.invoke()
        path = self.checkpoint_path(first)
        broken = json.loads(path.read_text())
        broken["checkpoint_sha256"] = "0" * 64
        path.write_text(json.dumps(broken), encoding="utf-8")
        code, outcome = self.invoke(run_id="102")
        self.assertEqual(code, 3)
        self.assertEqual(outcome["status"], "quarantined")
        self.assertEqual(json.loads(path.read_text())["checkpoint_sha256"], "0" * 64)
        quarantine = self.state_dir / "quarantine" / f"{first['generation_id']}.json"
        self.assertTrue(quarantine.is_file())

    def test_expired_artifact_is_explicitly_quarantined(self) -> None:
        expired = "2026-09-30T00:00:00Z"
        code, checkpoint = self.invoke(**{"--artifact-expires-at": expired})
        self.assertEqual(code, 3)
        self.assertEqual(checkpoint["status"], "quarantined")
        self.assertEqual(checkpoint["outcome"]["reason"], "input_expired")

    def test_existing_generation_can_be_closed_without_restoring_expired_input(self) -> None:
        def fail(_url: str, _timeout: float) -> str:
            raise TimeoutError("detail temporarily unavailable")

        code, original = self.invoke(
            fetcher=fail,
            **{"--artifact-expires-at": "2026-10-01T10:00:10Z", "--max-attempts": 1},
        )
        self.assertEqual(code, 2)
        self.assertEqual(original["status"], "retry")
        checkpoint_path = self.checkpoint_path(original)
        prior_observation = copy.deepcopy(original["last_observation"])
        prior_fencing_token = original["fencing_token"]
        durable_before = checkpoint_path.read_bytes()

        args = self.args(
            run_id="102",
            **{
                "--producer-run-id": "101",
                "--target-generation-id": original["generation_id"],
                "--input-error": "input_expired",
            },
        )
        args.candidate = args.diff = args.refresh_evidence = args.resume_enrichment_evidence = None
        with self.assertRaisesRegex(ValueError, "not_expired"):
            MODULE.process(args, fetcher=lambda *_args: self.fail("expired-input marker must not fetch"))
        self.assertEqual(checkpoint_path.read_bytes(), durable_before)

        self.now = "2026-10-01T10:00:11Z"
        args = self.args(
            run_id="102",
            **{
                "--producer-run-id": "101",
                "--target-generation-id": original["generation_id"],
                "--input-error": "input_expired",
            },
        )
        args.candidate = args.diff = args.refresh_evidence = args.resume_enrichment_evidence = None
        code, closed = MODULE.process(args, fetcher=lambda *_args: self.fail("expired-input marker must not fetch"))

        schema = json.loads((ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json").read_text())
        self.assertEqual(code, 3)
        self.assertEqual(closed["generation_id"], original["generation_id"])
        self.assertEqual(closed["status"], "quarantined")
        self.assertEqual(closed["outcome"]["reason"], "input_expired")
        self.assertEqual(closed["last_observation"], prior_observation)
        self.assertEqual(closed["fencing_token"], prior_fencing_token + 1)
        self.assertIsNone(closed["lease"])
        self.assertIsNone(closed["request_reservation"])
        result = json.loads((self.output_dir / "upstream-catalogue-processing-result.json").read_text())
        self.assertFalse(result["candidate_available"])
        self.assertFalse(result["processing_replay"])
        self.assertEqual(result["source_id"], "data_go_kr")
        self.assertEqual(result["producer_run_id"], "101")
        self.assertEqual(result["processor_run_id"], "102")
        self.assertIs(MODULE.verify_checkpoint(closed, schema), closed)
        index = json.loads((self.state_dir / "sources/data_go_kr/index.json").read_text())
        indexed = next(row for row in index["generations"] if row["generation_id"] == original["generation_id"])
        self.assertEqual(indexed["status"], "quarantined")

    def test_new_collector_missing_artifact_is_distinct_from_existing_generation_marker(self) -> None:
        args = self.args(run_id="103", **{"--input-error": "artifact_missing"})
        args.candidate = args.diff = args.refresh_evidence = None
        code, checkpoint = MODULE.process(args, fetcher=lambda *_args: self.fail("missing collector artifact must not fetch"))

        self.assertEqual(code, 3)
        self.assertEqual(checkpoint["status"], "quarantined")
        self.assertEqual(checkpoint["outcome"]["reason"], "artifact_missing")
        self.assertIsNone(checkpoint["generation_inputs"]["candidate_sha256"])
        result = self.output_dir / "upstream-catalogue-processing-result.json"
        self.assertTrue(result.is_file())
        result_value = json.loads(result.read_text())
        self.assertEqual(result_value["generation_id"], checkpoint["generation_id"])
        self.assertFalse(result_value["candidate_available"])
        self.assertFalse(result_value["processing_replay"])
        self.assertEqual(result_value["source_id"], "data_go_kr")
        self.assertEqual(result_value["producer_run_id"], "103")
        self.assertEqual(result_value["processor_run_id"], "103")
        self.assertEqual(len(checkpoint["output_digests"]), 1)
        entry = checkpoint["output_digests"][0]
        self.assertEqual(entry["path"], result.name)
        self.assertEqual(entry["bytes"], result.stat().st_size)
        self.assertEqual(entry["sha256"], MODULE.file_sha256(result))
        self.assertEqual(
            checkpoint["output_artifact"]["bundle_manifest_sha256"],
            MODULE.sha256_bytes(MODULE.canonical_json(checkpoint["output_digests"])),
        )
        self.assertTrue((self.output_dir / "upstream-catalogue-checkpoint-receipt.json").is_file())

    def test_duplicate_ids_and_changed_guides_are_not_silently_skipped(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplicate id"):
            MODULE.unique_rows([self.new_link, self.new_link], "candidate")
        changed = copy.deepcopy(self.old_link)
        changed["source"]["raw"]["guide_url"] = "https://www.data.go.kr/guide/changed.pdf"
        queued, retained, _ = MODULE.detail_queue([self.old_link], [changed])
        self.assertEqual(queued[0]["reason"], "changed_link_source")
        self.assertEqual(retained, [])

    def test_missing_original_guide_can_be_enriched_with_exact_page_observation(self) -> None:
        code, checkpoint = self.invoke()
        self.assertEqual(code, 0)
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        record = next(row for row in evidence["records"] if row["api_key"]["id"] == "2")
        self.assertIsNone(record["guide_sha256"])
        self.assertEqual(record["source_provenance"]["page_url"], "https://www.data.go.kr/data/2/openapi.do")
        self.assertEqual(record["source_provenance"]["effective_url"], record["source_provenance"]["page_url"])
        self.assertEqual(checkpoint["detail_records"][-1]["status"], "enriched")

    def test_observed_guide_url_is_separately_bound_from_original_guide(self) -> None:
        page = '<a href="https://www.data.go.kr/guide/2.pdf">사용자 가이드</a><a href="https://api.example.gov/detail" onclick="fn_LinkApiRequest()">API</a>'
        self.new_link["source"]["raw"].pop("guide_url", None)
        self.candidate_path.write_text(json.dumps([self.old_link, self.new_link]), encoding="utf-8")
        self.baseline_path.write_text(json.dumps([self.old_link]), encoding="utf-8")
        code, _ = self.invoke(fetcher=lambda _url, _timeout: page)
        self.assertEqual(code, 0)
        evidence = json.loads((self.output_dir / "upstream-catalogue-enrichment-evidence.json").read_text())
        record = next(row for row in evidence["records"] if row["api_key"]["id"] == "2")
        expected = "https://www.data.go.kr/guide/2.pdf"
        self.assertIsNone(record["guide_sha256"])
        self.assertEqual(record["observed_guide_url"], expected)
        self.assertEqual(record["observed_guide_url_sha256"], MODULE.sha256_bytes(expected.encode("utf-8")))

    def test_detail_page_with_wrong_effective_url_and_digest_is_quarantined(self) -> None:
        wrong = MODULE.DetailPageObservation(
            body="<a href='https://api.example.gov/detail' onclick='fn_LinkApiRequest()'>API</a>",
            page_url="https://www.data.go.kr/data/2/openapi.do",
            effective_url="https://www.data.go.kr/data/3/openapi.do",
            page_sha256="0" * 64,
            observed_at="2026-10-01T10:00:00Z",
        )
        args = self.args(**{"--execution-mode": "fixture"})
        code, checkpoint = MODULE.process(args, fetcher=lambda _url, _timeout: wrong, sleeper=lambda _delay: None)
        self.assertEqual(code, 2)
        self.assertEqual(checkpoint["detail_records"][-1]["status"], "quarantined")
        self.assertEqual(checkpoint["outcome"]["composer_status"], "no_safe_change")

    def test_live_mode_rejects_fixture_composer_and_injected_test_clock(self) -> None:
        args = self.args(**{"--execution-mode": "live"})
        with self.assertRaisesRegex(ValueError, "fixture_composer_forbidden_in_live_mode"):
            MODULE.process(args)
        args.fixture_composer = None
        with self.assertRaisesRegex(ValueError, "injected_test_clock_forbidden_in_live_mode"):
            MODULE.process(args)

    def test_live_mode_requires_distinct_processor_and_artifact_run_identity(self) -> None:
        args = self.args(**{
            "--execution-mode": "live", "--processor-run-id": "101",
            "--processor-artifact-run-id": "5001",
        })
        args.now = None
        args.fixture_composer = None
        args.allow_fixture_composer = False
        with self.assertRaisesRegex(ValueError, "processor_run_id_invalid"):
            MODULE.process(args)

    def test_redirect_secret_url_and_response_byte_cap_are_rejected(self) -> None:
        handler = MODULE.SameHostRedirectHandler()
        request = urllib.request.Request("https://www.data.go.kr/data/2/openapi.do")
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(request, None, 302, "Found", {}, "https://attacker.example/collect?token=secret")
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(request, None, 302, "Found", {}, "https://www.data.go.kr/data/3/openapi.do")
        self.assertFalse(MODULE.safe_operation({"endpoint": "https://api.example.gov/x?serviceKey=secret"}))
        too_large = FakeResponse(content_length=str(MODULE.MAX_DETAIL_BYTES + 1))
        with mock.patch.object(MODULE.urllib.request, "build_opener", return_value=FakeOpener(too_large)):
            with self.assertRaisesRegex(ValueError, "too_large"):
                MODULE.fetch_public_detail("https://www.data.go.kr/data/2/openapi.do")

    def test_partial_composer_outputs_never_become_ready(self) -> None:
        self.composer_path.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
        code, checkpoint = self.invoke()
        self.assertEqual(code, 3)
        self.assertEqual(checkpoint["status"], "quarantined")
        self.assertIn("composer_output_missing", checkpoint["outcome"]["reason"])

    def test_shallow_verify_checkout_requires_only_the_pinned_subject_commit(self) -> None:
        helper = MODULE.SEOUL_DECLARATION
        prefix = helper.DECLARATION["historical_operation_prefix"]
        pinned_commit = prefix["source_main_commit"]
        source_path = prefix["source_path"]

        # The Verify workflow's exact fetch makes this the admitted-pin control.
        admitted = helper.validate_committed_prefix_snapshot(ROOT)
        self.assertEqual(admitted["commit"], pinned_commit)
        self.assertEqual(admitted["source_manifest_sha256"], prefix["source_manifest_sha256"])
        workflow = (ROOT / ".github/workflows/verify-release.yml").read_text(encoding="utf-8")
        exact_fetch = f"git fetch --no-tags --depth=1 origin {pinned_commit}"
        self.assertIn(exact_fetch, workflow)
        self.assertLess(
            workflow.index(exact_fetch),
            workflow.index("python -m unittest tests/test_process_upstream_catalogue_candidate.py"),
        )

        with tempfile.TemporaryDirectory(prefix="seoul-historical-pin-shallow-") as temp:
            temp_root = pathlib.Path(temp)
            seed = temp_root / "seed"
            shallow = temp_root / "shallow"
            seed.mkdir()
            env = os.environ.copy()
            env["GIT_LFS_SKIP_SMUDGE"] = "1"

            def git(*args: str, cwd: pathlib.Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ("git", *args), cwd=cwd, env=env, text=True,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check,
                )

            pointer = git("show", f"{pinned_commit}:{source_path}", cwd=ROOT).stdout.encode("ascii")
            registry = seed / source_path
            registry.parent.mkdir(parents=True)
            registry.write_bytes(pointer)
            git("init", "--quiet", cwd=seed)
            git("checkout", "--quiet", "-b", "current", cwd=seed)
            git("add", source_path, cwd=seed)
            git(
                "-c", "user.name=Datapan test", "-c", "user.email=datapan-test@example.invalid",
                "commit", "--quiet", "-m", "current source fixture", cwd=seed,
            )
            (seed / "README").write_text("second commit creates a real shallow boundary\n", encoding="utf-8")
            git("add", "README", cwd=seed)
            git(
                "-c", "user.name=Datapan test", "-c", "user.email=datapan-test@example.invalid",
                "commit", "--quiet", "-m", "shallow checkout head", cwd=seed,
            )
            git(
                "clone", "--quiet", "--depth=1", "--no-tags", "--single-branch", "--branch", "current",
                seed.as_uri(), str(shallow),
            )
            git("-C", str(shallow), "remote", "set-url", "origin", str(ROOT))

            self.assertTrue((shallow / ".git/shallow").is_file())
            absent = git(
                "-C", str(shallow), "rev-parse", "--verify", f"{pinned_commit}^{{commit}}", check=False,
            )
            self.assertNotEqual(absent.returncode, 0, "depth-1 checkout unexpectedly contains the historical pin")
            with self.assertRaises(helper.DeclarationError) as missing:
                helper.validate_committed_prefix_snapshot(shallow)
            self.assertEqual(str(missing.exception), "portal_historical_source_commit_unavailable")

            git(
                "-C", str(shallow), "fetch", "--quiet", "--no-tags", "--depth=1", "origin", pinned_commit,
            )
            present = git(
                "-C", str(shallow), "rev-parse", "--verify", f"{pinned_commit}^{{commit}}",
            )
            self.assertEqual(present.stdout.strip(), pinned_commit)
            source_pin = helper.validate_committed_prefix_snapshot(shallow)
            self.assertEqual(source_pin["commit"], pinned_commit)
            self.assertEqual(source_pin["source_manifest_sha256"], prefix["source_manifest_sha256"])
            self.assertEqual(source_pin["source_file_git_blob_sha1"], prefix["source_file_git_blob_sha1"])
            self.assertFalse(source_pin["materialized_registry_verified"])

    def test_unqueued_retry_outcome_omits_legacy_unproven_link_diagnostic(self) -> None:
        """Legacy detail_retry_state unproven-link diagnostics must not corrupt unqueued retry outcomes."""
        import jsonschema

        row_one = copy.deepcopy(self.new_link)
        row_two = copy.deepcopy(self.new_link)
        row_two["id"] = "3"
        row_two["title"] = "Second Link API"
        row_two["source"]["url"] = "https://www.data.go.kr/data/3/openapi.do"
        row_two["source"]["raw"]["api_id"] = "3"
        row_two["source"]["raw"]["meta_url"] = "https://www.data.go.kr/data/3/openapi.do"
        row_two["source"]["raw"]["title"] = "Second Link API"
        self.baseline_path.write_text(json.dumps([self.old_link]), encoding="utf-8")
        self.candidate_path.write_text(json.dumps([self.old_link, row_one, row_two]), encoding="utf-8")

        index_path = self.state_dir / "sources/data_go_kr/index.json"
        index_path.parent.mkdir(parents=True, exist_ok=True)
        index_path.write_text(json.dumps({
            "schema_version": MODULE.CHECKPOINT_SCHEMA,
            "source_id": "data_go_kr",
            "detail_queue_cursor": 0,
            "generations": [],
            "detail_retry_state": {
                "3": {
                    "source_sha256": MODULE.source_fingerprint(row_two),
                    "guide_sha256": MODULE.guide_fingerprint(row_two),
                    "attempts": 2,
                    "last_attempt_at": "2026-10-05T07:01:15Z",
                    "failure_diagnostic": {
                        "code": "resolved_link_operation_contract_unproven",
                        "phase": "resolver",
                    },
                },
            },
        }, sort_keys=True), encoding="utf-8")

        def fail_detail(_url: str, _timeout: float) -> MODULE.DetailPageObservation:
            raise TimeoutError("simulated timeout")

        code, _checkpoint = self.invoke(
            fetcher=fail_detail,
            **{"--max-attempts": "1", "--max-queue": "1", "--retries-per-detail": "1"},
        )
        self.assertEqual(code, 2)
        enrichment_path = self.output_dir / "upstream-catalogue-enrichment-evidence.json"
        enrichment = json.loads(enrichment_path.read_text(encoding="utf-8"))
        schema = json.loads(
            (ROOT / "schemas/datapan.catalogue-enrichment-evidence.v1.schema.json").read_text(encoding="utf-8"),
        )
        jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(enrichment)
        outcome_two = next(
            row for row in enrichment["worker_outcomes"] if row["api_key"]["id"] == "3"
        )
        self.assertNotIn("failure_diagnostic", outcome_two)

    def test_shared_expiry_requires_all_inputs_and_bound_output_expired_and_no_live_lease(self) -> None:
        cutoff = "2026-12-04T00:42:16Z"
        live = "2026-12-04T00:42:17Z"
        now = MODULE.parse_timestamp(cutoff)
        checkpoint = {
            "lease": {"expires_at": cutoff},
            "input_artifacts": [{"expires_at": cutoff}, {"expires_at": cutoff}],
            "output_artifact": {"artifact_id": "42", "expires_at": cutoff},
        }
        expired = MODULE.checkpoint_artifacts_and_lease_expired
        self.assertTrue(expired(checkpoint, now))
        for location in ("lease", "input_artifacts", "output_artifact"):
            with self.subTest(location=location):
                updated = copy.deepcopy(checkpoint)
                entry = updated[location] if location != "input_artifacts" else updated[location][1]
                entry["expires_at"] = live
                self.assertFalse(expired(updated, now))
                for bad in (None, "unknown", "2026-02-30T00:00:00Z", "2026-12-04T00:42:16"):
                    entry["expires_at"] = bad
                    with self.assertRaises(ValueError):
                        expired(updated, now)
        checkpoint["output_artifact"] = {"artifact_id": None, "expires_at": live}
        self.assertTrue(expired(checkpoint, now))
        del checkpoint["output_artifact"]
        self.assertTrue(expired(checkpoint, now))
        checkpoint["lease"]["expires_at"] = live
        checkpoint["input_artifacts"][1].pop("expires_at")
        with self.assertRaises(ValueError):
            expired(checkpoint, now)

    def test_shared_expiry_accepts_long_fraction_without_premature_expiry(self) -> None:
        checkpoint = {"input_artifacts": [{"expires_at": "2026-12-04T00:42:16.0000001Z"}]}
        cutoff = MODULE.parse_timestamp("2026-12-04T00:42:16Z")
        self.assertFalse(MODULE.checkpoint_artifacts_and_lease_expired(checkpoint, cutoff))
        self.assertTrue(MODULE.checkpoint_artifacts_and_lease_expired(checkpoint, cutoff + timedelta(microseconds=1)))
        checkpoint["input_artifacts"][0]["expires_at"] = "2026-12-04T00:42:16.000000000Z"
        self.assertTrue(MODULE.checkpoint_artifacts_and_lease_expired(checkpoint, cutoff))

    def test_plan_generation_retention_excludes_permanently_expired_active_slots(self) -> None:
        """Expired enriching/ready_retry checkpoints must not wedge active_generation_queue_full."""
        code, expired_cp = self.invoke(**{"--claim-only": None})
        self.assertEqual(code, 0)
        self.assertEqual(expired_cp["status"], "enriching")

        index_path = self.state_dir / "sources/data_go_kr/index.json"
        index = MODULE.load_json(index_path)
        generation_dir = self.checkpoint_path(expired_cp).parent

        prospective = copy.deepcopy(expired_cp)
        prospective_id = "f" * 64
        prospective.update({
            "generation_id": prospective_id,
            "status": "enriching",
            "last_heartbeat_at": "2026-12-11T08:00:00Z",
            "last_progress_at": "2026-12-11T08:00:00Z",
        })
        prospective["lease"] = {
            "owner_run_id": "999-1",
            "fencing_token": 1,
            "expires_at": "2026-12-11T08:45:00Z",
        }
        prospective["input_artifacts"][0]["expires_at"] = "2027-01-10T08:00:00Z"
        prospective["output_artifact"]["expires_at"] = "2027-01-10T08:00:00Z"
        prospective = MODULE.seal_checkpoint(prospective)

        # At 2026-12-11, expired_cp's lease and input artifact (from 2026-10) are expired.
        with mock.patch.object(MODULE, "DEFAULT_MAX_ACTIVE_GENERATIONS", 1):
            retained = MODULE.plan_generation_retention(index, generation_dir, prospective)
            self.assertIn(prospective_id, retained)

        # While expired_cp is still unexpired, the cap of 1 must still reject a second active slot.
        with mock.patch.object(MODULE, "DEFAULT_MAX_ACTIVE_GENERATIONS", 1):
            with self.assertRaisesRegex(ValueError, "active_generation_queue_full"):
                MODULE.plan_generation_retention(
                    index, generation_dir, prospective, now=MODULE.parse_timestamp(self.now),
                )

        expired_cp["input_artifacts"][0]["expires_at"] = "unknown"
        MODULE.atomic_write_json(self.checkpoint_path(expired_cp), MODULE.seal_checkpoint(expired_cp))
        self.assertIn(expired_cp["generation_id"], MODULE.plan_generation_retention(index, generation_dir, prospective))
        with mock.patch.object(MODULE, "DEFAULT_MAX_ACTIVE_GENERATIONS", 1):
            with self.assertRaisesRegex(ValueError, "active_generation_queue_full"):
                MODULE.plan_generation_retention(index, generation_dir, prospective)

    def test_main_stderr_surfaces_safe_value_error_code(self) -> None:
        """main() prints allowlisted safe ValueError codes on stderr while keeping result.reason safe."""
        import io as io_mod

        argv = [
            "--baseline", str(self.baseline_path),
            "--candidate", str(self.candidate_path),
            "--diff", str(self.diff_path),
            "--refresh-evidence", str(self.evidence_path),
            "--source-policy", str(self.policy_path),
            "--provider-index", str(self.provider_index_path),
            "--state-dir", str(self.state_dir),
            "--output-dir", str(self.output_dir),
            "--checkpoint-schema", str(ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json"),
            "--fixture-composer", str(self.composer_path),
            "--allow-fixture-composer",
            "--producer-run-id", "101",
            "--processor-run-id", "101",
            "--repository", "StatPan/datapan-registry",
            "--execution-mode", "fixture",
            "--producer-run-url", "https://github.com/StatPan/datapan-registry/actions/runs/101",
            "--now", self.now,
            "--claim-only",
        ]
        stderr_buf = io_mod.StringIO()
        with (
            mock.patch.object(MODULE, "process", side_effect=ValueError("active_generation_queue_full")),
            mock.patch.object(sys, "stderr", stderr_buf),
        ):
            rc = MODULE.main(argv)
        self.assertEqual(rc, 1)
        self.assertIn("valueerror (active_generation_queue_full)", stderr_buf.getvalue())
        result = json.loads((self.output_dir / "upstream-catalogue-processing-result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["reason"], "valueerror")

        # Raw non-allowlisted strings with spaces/URLs must never leak to stderr.
        stderr_buf2 = io_mod.StringIO()
        with (
            mock.patch.object(MODULE, "process", side_effect=ValueError("secret https://example.invalid/token=123")),
            mock.patch.object(sys, "stderr", stderr_buf2),
        ):
            rc2 = MODULE.main(argv)
        self.assertEqual(rc2, 1)
        self.assertEqual(stderr_buf2.getvalue().strip(), "FAIL upstream catalogue processor: valueerror")


if __name__ == "__main__":
    unittest.main()
