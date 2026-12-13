from __future__ import annotations

import copy
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest


ROOT = pathlib.Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import release_admission_receipts as admission  # noqa: E402


class ReleaseAdmissionReceiptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.temp.name)
        (self.root / "data").mkdir()
        (self.root / "data" / "registry.json").write_text('{"registry":true}\n', encoding="utf-8")
        artifact = self.root / "data" / "registry.json"
        manifest = {
            "schema_version": "datapan.release-manifest.v1",
            "generated_at": "2026-07-22T00:00:00Z",
            "datapan_version": "0.1.0-test",
            "provider": "data.go.kr",
            "source_registry": "data/registry.json",
            "artifact_count": 2,
            "artifacts": [
                {"path": "data/registry.json", "sha256": admission.file_digest(artifact)},
                {"path": "reports/health-runtime-observation-plan.v1.json", "kind": "verification_plan", "schema": "https://schemas.datapan.dev/datapan.health-runtime-observation-plan.v1.schema.json", "bytes": 0, "sha256": "0" * 64},
            ],
        }
        self.manifest_path = self.root / "manifest.json"
        self.plan_path = self.root / "reports" / "health-runtime-observation-plan.v1.json"
        self.plan_path.parent.mkdir(parents=True)
        projection = copy.deepcopy(manifest)
        projection["artifacts"][1].pop("bytes")
        projection["artifacts"][1].pop("sha256")
        self.plan_binding = hashlib.sha256(json.dumps(projection, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        self.plan_path.write_text(json.dumps({"manifest_binding": {"sha256": self.plan_binding}}), encoding="utf-8")
        manifest["artifacts"][1]["bytes"] = self.plan_path.stat().st_size
        manifest["artifacts"][1]["sha256"] = admission.file_digest(self.plan_path)
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.schema = admission.load_json(ROOT / "schemas/datapan.release-receipt-admission.v1.schema.json")
        self.policy = admission.load_json(ROOT / "policy/release-receipt-admission.json")
        self.policy_path = ROOT / "policy/release-receipt-admission.json"
        _, self.manifest_digest, self.source_digest = admission.validate_manifest(self.manifest_path, check_artifacts=True)
        self.artifact_roots: dict[str, pathlib.Path] = {}
        for kind, contract in self.policy["producer_contracts"].items():
            root = self.artifact_roots.setdefault(contract["repository"], self.root / "producer-artifacts" / contract["repository"].split("/")[1])
            receipt_path = root / "receipts" / f"{kind}.json"
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            receipt_path.write_text(json.dumps({"producer_fixture": kind}) + "\n", encoding="utf-8")
        self.aggregate_path = self.artifact_roots["StatPan/datapan-health"] / "runs" / "fixture-run-42.json"
        self.aggregate_path.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def receipt(self, kind: str, *, shard: int | None = None) -> dict:
        contract = self.policy["producer_contracts"][kind]
        value = {
            "schema_version": admission.SCHEMA_VERSION,
            "generated_at": "2026-07-22T00:00:00Z",
            "receipt_kind": kind,
            "producer": {"repository": contract["repository"], "revision": "a" * 40, "receipt_path": f"receipts/{kind}.json", "receipt_sha256": admission.file_digest(self.artifact_roots[contract["repository"]] / "receipts" / f"{kind}.json")},
            "registry": {"manifest_path": self.manifest_path.as_posix(), "manifest_sha256": self.manifest_digest, "source_path": "data/registry.json", "source_sha256": self.source_digest, "policy_path": self.policy_path.as_posix(), "policy_sha256": admission.file_digest(self.policy_path)},
            "outcome": contract["outcomes"][0],
            "scope": {"provider": contract.get("provider", "data.go.kr"), "subject": contract["subject"]},
            "redaction": {"secret_values_present": False, "secret_hashes_present": False, "request_urls_present": False, "response_bodies_present": False, "forbidden_fields_checked": ["credential_value", "credential_hash", "authorization_header", "service_key", "api_key"]},
        }
        if kind in {admission.RUNTIME_KIND, admission.LIVE_KIND}:
            value["outcome"] = "verified"
            if kind == admission.RUNTIME_KIND:
                value["execution"] = {"run_id": "run-42", "shard_count": 8, "shard_index": shard, "shard_digest": f"{shard:064x}", "batch_size": 100, "max_parallelism": 2, "per_operation_timeout_seconds": 20, "terminal_state": "verified"}
            else:
                value["live_execution"] = {"run_id": "run-42", "shard_count": 8, "batch_size": 100, "max_parallelism": 2, "per_operation_timeout_seconds": 20, "terminal_state": "verified"}
            value["execution_plan"] = {"path": "reports/health-runtime-observation-plan.v1.json", "sha256": admission.file_digest(self.plan_path), "manifest_binding_sha256": self.plan_binding}
            value["producer"]["aggregate_path"] = "runs/fixture-run-42.json"
            value["producer"]["aggregate_sha256"] = "0" * 64
            source_redaction = {"secret_values_removed": True, "secret_hashes_removed": True, "authorization_headers_removed": True, "credential_bearing_urls_removed": True, "raw_provider_text_removed": True, "raw_provider_urls_removed": True, "response_bodies_removed": True, "response_rows_removed": True, "user_identity_removed": True}
            aggregate_shards = [
                {
                    "index": index,
                    "receipt_available": True,
                    "completed": True,
                    "manifest_sha256": value["registry"]["manifest_sha256"],
                    "policy_sha256": value["registry"]["policy_sha256"],
                    "scope": admission.RUNTIME_SCOPE,
                    "terminal_state": "verified",
                    "observed_at": "2026-07-22T00:00:00Z",
                    "redaction": source_redaction,
                }
                for index in range(8)
            ]
            if kind == admission.RUNTIME_KIND:
                aggregate_shards[shard].update({"receipt_path": value["producer"]["receipt_path"], "receipt_sha256": value["producer"]["receipt_sha256"], "shard_digest": value["execution"]["shard_digest"]})
            aggregate = {"schema_version": "datapan.health-bounded-observation-run.v1", "producer": {"repository": "StatPan/datapan-health", "revision": "a" * 40}, "registry": {"manifest_sha256": value["registry"]["manifest_sha256"], "source_sha256": value["registry"]["source_sha256"], "policy_sha256": value["registry"]["policy_sha256"]}, "run": {"run_id": "run-42", "started_at": "2026-07-21T23:59:00Z", "completed_at": "2026-07-22T00:00:00Z", "shard_count": 8, "batch_size": 100, "max_parallel": 2, "timeout_ms": 20000}, "shards": aggregate_shards, "aggregate": {"terminal_state": "verified", "completeness": "complete", "timed_out": False}, "redaction": source_redaction}
            self.aggregate_path.write_text(json.dumps(aggregate), encoding="utf-8")
            value["producer"]["aggregate_sha256"] = admission.file_digest(self.aggregate_path)
            if kind == admission.LIVE_KIND:
                value["producer"]["receipt_path"] = value["producer"]["aggregate_path"]
                value["producer"]["receipt_sha256"] = value["producer"]["aggregate_sha256"]
        value["receipt_digest"] = admission.canonical_digest(value)
        return value

    def validate(self, receipt: dict, *, admission_time: str = "2026-07-22T00:05:00Z", pre_publication: bool = False) -> None:
        admission.validate_receipt(receipt, schema=self.schema, policy=self.policy, policy_path=self.policy_path, manifest_path=self.manifest_path, manifest_sha256=self.manifest_digest, source_sha256=self.source_digest, artifact_roots=self.artifact_roots, admitted_at=admission.parse_time(admission_time, "test admission time"), label="fixture", pre_publication=pre_publication)

    def test_all_producer_kinds_are_admitted_with_immutable_bindings(self) -> None:
        for kind in self.policy["producer_contracts"]:
            self.validate(self.receipt(kind, shard=0 if kind == admission.RUNTIME_KIND else None))

    def test_checked_in_fixtures_follow_documented_local_admission_command(self) -> None:
        fixture_root = pathlib.Path("tests/fixtures/release-admission")
        result = subprocess.run(
            [
                sys.executable,
                "scripts/validate-release-admission-receipts.py",
                "--manifest",
                str(fixture_root / "manifest.json"),
                "--check-manifest-artifacts",
                "--admission-time",
                "2026-07-22T01:00:00Z",
                "--producer-artifact-root",
                f"StatPan/datapan-data={fixture_root / 'producer-artifacts' / 'datapan-data'}",
                "--producer-artifact-root",
                f"StatPan/datapan-health={fixture_root / 'producer-artifacts' / 'datapan-health'}",
                "--producer-artifact-root",
                f"StatPan/datapan-cli={fixture_root / 'producer-artifacts' / 'datapan-cli'}",
                str(fixture_root / "catalog-observation.json"),
                str(fixture_root / "cli-consumer-smoke.json"),
                str(fixture_root / "runtime-freshness-shard-0.json"),
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("receipts=3", result.stdout)

    def test_secret_bearing_receipt_is_rejected(self) -> None:
        receipt = self.receipt("catalog_observation")
        receipt["scope"]["provider"] = "data.go.kr Bearer abcdefghijklmnopqrstuvwxyz"
        receipt["receipt_digest"] = admission.canonical_digest(receipt)
        with self.assertRaisesRegex(ValueError, "secret"):
            self.validate(receipt)

    def test_unsafe_url_raw_body_and_identity_are_rejected_without_echo(self) -> None:
        cases = [
            ("scope.provider", "https://provider.example/?serviceKey=super-secret-token"),
            ("scope.subject", "operator@example.com"),
            ("response_body", "super-secret-response-body"),
        ]
        for field, value in cases:
            with self.subTest(field=field):
                receipt = self.receipt("catalog_observation")
                if field.startswith("scope."):
                    receipt["scope"][field.split(".")[1]] = value
                else:
                    receipt[field] = value
                receipt["receipt_digest"] = admission.canonical_digest(receipt)
                with self.assertRaises(ValueError) as caught:
                    self.validate(receipt)
                self.assertNotIn(value, str(caught.exception))

    def test_canonical_digest_excludes_its_own_field_but_detects_payload_tampering(self) -> None:
        receipt = self.receipt("catalog_observation")
        digest = receipt["receipt_digest"]
        self.assertEqual(digest, admission.canonical_digest(receipt))
        receipt["outcome"] = "material_change"
        with self.assertRaisesRegex(ValueError, "receipt_digest"):
            self.validate(receipt)

    def test_stale_and_future_receipts_fail_at_the_explicit_admission_time(self) -> None:
        for generated_at, reason in (("2026-07-20T00:00:00Z", "stale"), ("2026-07-23T00:00:00Z", "future")):
            with self.subTest(generated_at=generated_at):
                receipt = self.receipt("catalog_observation")
                receipt["generated_at"] = generated_at
                receipt["receipt_digest"] = admission.canonical_digest(receipt)
                with self.assertRaisesRegex(ValueError, reason):
                    self.validate(receipt)

    def test_malformed_timestamp_fails_schema_format_validation(self) -> None:
        receipt = self.receipt("catalog_observation")
        receipt["generated_at"] = "not-a-time"
        receipt["receipt_digest"] = admission.canonical_digest(receipt)
        with self.assertRaisesRegex(ValueError, "schema validation format"):
            self.validate(receipt)

    def test_manifest_paths_reject_traversal_and_symlink_escape(self) -> None:
        outside = self.root.parent / "outside-registry.json"
        outside.write_text('{"outside":true}\n', encoding="utf-8")
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        manifest["source_registry"] = "../outside-registry.json"
        manifest["artifacts"] = [{"path": "../outside-registry.json", "sha256": admission.file_digest(outside)}]
        manifest["artifact_count"] = 1
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "escapes"):
            admission.validate_manifest(self.manifest_path, check_artifacts=True)
        manifest["source_registry"] = "data/registry.json"
        manifest["artifacts"] = [{"path": "data/registry.json", "sha256": admission.file_digest(self.root / "data" / "registry.json")}]
        link = self.root / "data" / "escaped-link.json"
        link.symlink_to(outside)
        manifest["source_registry"] = "data/escaped-link.json"
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "escapes"):
            admission.validate_manifest(self.manifest_path, check_artifacts=False)

    def test_producer_receipt_digest_and_path_are_verified_against_artifact_root(self) -> None:
        receipt = self.receipt("catalog_observation")
        receipt["producer"]["receipt_sha256"] = "0" * 64
        receipt["receipt_digest"] = admission.canonical_digest(receipt)
        with self.assertRaisesRegex(ValueError, "producer receipt digest"):
            self.validate(receipt)
        receipt = self.receipt("catalog_observation")
        receipt["producer"]["receipt_path"] = "../outside.json"
        receipt["receipt_digest"] = admission.canonical_digest(receipt)
        with self.assertRaisesRegex(ValueError, "escapes"):
            self.validate(receipt)

    def test_manifest_digest_mismatch_is_rejected(self) -> None:
        receipt = self.receipt("cli_consumer_smoke")
        receipt["registry"]["manifest_sha256"] = "0" * 64
        receipt["receipt_digest"] = admission.canonical_digest(receipt)
        with self.assertRaisesRegex(ValueError, "manifest binding"):
            self.validate(receipt)

    def test_source_path_mismatch_is_rejected(self) -> None:
        receipt = self.receipt("catalog_observation")
        receipt["registry"]["source_path"] = "data/other-registry.json"
        receipt["receipt_digest"] = admission.canonical_digest(receipt)
        with self.assertRaisesRegex(ValueError, "source path"):
            self.validate(receipt)

    def test_runtime_receipts_require_all_eight_unique_shards(self) -> None:
        receipts = [self.receipt(admission.RUNTIME_KIND, shard=index) for index in range(8)]
        self.assertEqual(admission.validate_runtime_completeness(receipts), "run-42")
        with self.assertRaisesRegex(ValueError, "indexes"):
            admission.validate_runtime_completeness(receipts[:-1] + [self.receipt(admission.RUNTIME_KIND, shard=6)])
        receipts = [self.receipt(admission.RUNTIME_KIND, shard=index) for index in range(8)]
        receipts[-1]["producer"]["revision"] = "c" * 40
        with self.assertRaisesRegex(ValueError, "producer repository and revision"):
            admission.validate_runtime_completeness(receipts)
        receipts = [self.receipt(admission.RUNTIME_KIND, shard=index) for index in range(8)]
        receipts[-1]["registry"]["source_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "Registry manifest/source binding"):
            admission.validate_runtime_completeness(receipts)
        receipts = [self.receipt(admission.RUNTIME_KIND, shard=index) for index in range(8)]
        receipts[-1]["scope"]["provider"] = "other-provider"
        with self.assertRaisesRegex(ValueError, "runtime scope"):
            admission.validate_runtime_completeness(receipts)

    def test_partial_or_byte_drifted_health_aggregate_cannot_admit_an_outer_shard(self) -> None:
        receipt = self.receipt(admission.RUNTIME_KIND, shard=0)
        aggregate = json.loads(self.aggregate_path.read_text(encoding="utf-8"))
        aggregate["shards"][3]["receipt_available"] = False
        self.aggregate_path.write_text(json.dumps(aggregate), encoding="utf-8")
        receipt["producer"]["aggregate_sha256"] = admission.file_digest(self.aggregate_path)
        receipt["receipt_digest"] = admission.canonical_digest(receipt)
        with self.assertRaisesRegex(ValueError, "unavailable or incomplete"):
            self.validate(receipt)

        receipt = self.receipt(admission.RUNTIME_KIND, shard=0)
        receipt["producer"]["aggregate_sha256"] = "0" * 64
        receipt["receipt_digest"] = admission.canonical_digest(receipt)
        with self.assertRaisesRegex(ValueError, "aggregate digest"):
            self.validate(receipt)

    def test_health_canary_is_not_a_runtime_freshness_scope(self) -> None:
        receipt = self.receipt(admission.RUNTIME_KIND, shard=0)
        receipt["scope"]["subject"] = "health_probe_canary"
        receipt["receipt_digest"] = admission.canonical_digest(receipt)
        with self.assertRaisesRegex(ValueError, "scope.subject"):
            self.validate(receipt)
        receipt = self.receipt(admission.RUNTIME_KIND, shard=0)
        receipt["scope"]["provider"] = "data.go.kr"
        receipt["receipt_digest"] = admission.canonical_digest(receipt)
        with self.assertRaisesRegex(ValueError, "scope.provider"):
            self.validate(receipt)

    def test_runtime_plan_digest_and_manifest_binding_fail_closed(self) -> None:
        receipt = self.receipt(admission.RUNTIME_KIND, shard=0)
        receipt["execution_plan"]["sha256"] = "0" * 64
        receipt["receipt_digest"] = admission.canonical_digest(receipt)
        with self.assertRaisesRegex(ValueError, "execution plan digest"):
            self.validate(receipt)
        receipt = self.receipt(admission.RUNTIME_KIND, shard=0)
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        manifest["provider"] = "other"
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "manifest binding"):
            self.validate(receipt)

    def test_live_release_is_a_distinct_600_second_complete_aggregate_gate(self) -> None:
        live = self.receipt(admission.LIVE_KIND)
        self.validate(live, admission_time="2026-07-22T00:09:59Z")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.validate(live, admission_time="2026-07-22T00:10:01Z")
        future = self.receipt(admission.LIVE_KIND)
        future["generated_at"] = "2026-07-22T00:05:01Z"
        future["receipt_digest"] = admission.canonical_digest(future)
        with self.assertRaisesRegex(ValueError, "future"):
            self.validate(future, admission_time="2026-07-22T00:05:00Z")
        self.assertEqual(admission.validate_required_live_release([live]), live)
        with self.assertRaisesRegex(ValueError, "health_live_observation"):
            admission.validate_required_live_release([self.receipt(admission.RUNTIME_KIND, shard=0)])

    def observed_catalog(self) -> tuple[dict, dict]:
        envelope = self.receipt("catalog_observation")
        envelope["scope"]["provider"] = "data_go_kr"
        self.data_root = self.artifact_roots[envelope["producer"]["repository"]]
        candidate = self.data_root / "candidate.json"
        full_diff = self.data_root / "full-diff.json"
        candidate_digest = self.write_data_artifact(candidate, {
            "schema_version": "datapan.catalog-candidate.v1", "provenance": "fixture", "records": [],
        })
        inputs = {f"{when}_normalized_candidate_sha256": candidate_digest for when in ("previous", "current")}
        diff_digest = self.write_data_artifact(full_diff, {
            "schema_version": "datapan.catalog-full-diff.v1", **inputs, "changes": [],
        })
        producer = {
            "schema_version": "datapan.catalog-observation-receipt.v1",
            "provenance": {"kind": "observed_provider", "observed_provider_evidence": True},
            "collector": {"revision": envelope["producer"]["revision"]},
            "observation_time": envelope["generated_at"],
            "registry_baseline": {"reference": "manifest.json", "binding_kind": "registry_candidate_manifest", "sha256": self.manifest_digest},
            "outcome": "no_change",
            "collection": {"state": "complete"},
            "counts": {"previous_records": 0, "current_records": 0, "changes": 0},
            "redaction": {"credential_values_present": False, "credential_bearing_urls_present": False, "raw_response_bodies_present": False},
            "catalog_inputs": inputs,
            "candidate": {"sha256": candidate_digest, "record_count": 0},
            "full_diff": {"sha256": diff_digest, "change_count": 0, "summary": {"counts": {"new": 0, "changed": 0, "deleted": 0, "unchanged": 0}, "changes": []}},
        }
        self.bind_catalog_bytes(envelope, producer)
        return envelope, producer

    @staticmethod
    def write_data_artifact(path: pathlib.Path, value: dict) -> str:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        path.write_bytes(raw + b"\n")
        return hashlib.sha256(raw).hexdigest()

    def bind_catalog_bytes(self, envelope: dict, evidence: dict | bytes, *, sign: bool = True) -> None:
        if isinstance(evidence, dict):
            if sign:
                unsigned = {key: value for key, value in evidence.items() if key != "receipt_sha256"}
                encoded = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
                evidence["receipt_sha256"] = hashlib.sha256(encoded).hexdigest()
            evidence = json.dumps(evidence).encode()
        (self.data_root / envelope["producer"]["receipt_path"]).write_bytes(evidence)
        envelope["producer"]["receipt_sha256"] = hashlib.sha256(evidence).hexdigest()
        envelope["receipt_digest"] = admission.canonical_digest(envelope)

    def validate_pre_publication(
        self, receipts: list[dict], *, admitted_at: str = "2026-07-22T00:05:00Z",
        candidate_path: str | None = "candidate.json", full_diff_path: str | None = "full-diff.json",
    ) -> tuple[dict, dict]:
        return admission.validate_required_pre_publication(
            receipts, schema=self.schema, policy_path=self.policy_path, manifest_path=self.manifest_path,
            artifact_roots=self.artifact_roots,
            admitted_at=admission.parse_time(admitted_at, "test admission time"),
            candidate_path=candidate_path, full_diff_path=full_diff_path,
        )

    def test_pre_publication_requires_exactly_data_and_live_health_receipts(self) -> None:
        catalog, _ = self.observed_catalog()
        live = self.receipt(admission.LIVE_KIND)
        self.assertEqual(self.validate_pre_publication([live, catalog]), (catalog, live))
        invalid_packets = [
            [catalog],
            [live],
            [catalog, catalog],
            [catalog, live, live],
            [catalog, self.receipt(admission.RUNTIME_KIND, shard=0)],
            [catalog, self.receipt("cli_consumer_smoke")],
        ]
        for packet in invalid_packets:
            with self.subTest(kinds=[receipt["receipt_kind"] for receipt in packet]):
                with self.assertRaisesRegex(ValueError, "catalog_observation.*health_live_observation"):
                    admission.validate_required_pre_publication(
                        packet, schema=self.schema, policy_path=self.policy_path, manifest_path=self.manifest_path,
                        artifact_roots=self.artifact_roots,
                        admitted_at=admission.parse_time("2026-07-22T00:05:00Z", "test admission time"),
                        candidate_path="candidate.json", full_diff_path="full-diff.json",
                    )

    def test_pre_publication_requires_successful_outcomes_but_keeps_diagnostics(self) -> None:
        catalog, _ = self.observed_catalog()
        live = self.receipt(admission.LIVE_KIND)
        failed_catalog = {**catalog, "outcome": "collection_failure"}
        failed_catalog["receipt_digest"] = admission.canonical_digest(failed_catalog)
        with self.assertRaisesRegex(ValueError, "successful Data"):
            self.validate_pre_publication([failed_catalog, live])
        for state in ("failed", "skipped", "unknown"):
            with self.subTest(state=state):
                aggregate = admission.load_json(self.aggregate_path)
                aggregate["aggregate"]["terminal_state"] = state
                for shard in aggregate["shards"]:
                    shard["terminal_state"] = state
                self.aggregate_path.write_text(json.dumps(aggregate), encoding="utf-8")
                live["producer"]["aggregate_sha256"] = live["producer"]["receipt_sha256"] = admission.file_digest(self.aggregate_path)
                live["outcome"] = live["live_execution"]["terminal_state"] = state
                live["receipt_digest"] = admission.canonical_digest(live)
                with self.assertRaisesRegex(ValueError, "verified Health"):
                    self.validate_pre_publication([catalog, live])

    def test_pre_publication_rejects_verified_health_aggregate_with_nonverified_shard(self) -> None:
        catalog, _ = self.observed_catalog()
        live = self.receipt(admission.LIVE_KIND)
        aggregate = admission.load_json(self.aggregate_path)
        aggregate["shards"][0]["terminal_state"] = "failed"
        self.aggregate_path.write_text(json.dumps(aggregate), encoding="utf-8")
        live["producer"]["aggregate_sha256"] = live["producer"]["receipt_sha256"] = admission.file_digest(self.aggregate_path)
        live["receipt_digest"] = admission.canonical_digest(live)
        self.validate(live)
        with self.assertRaisesRegex(ValueError, "requires verified shards"):
            self.validate_pre_publication([catalog, live])

    def test_pre_publication_validates_actual_data_observation_time(self) -> None:
        catalog, evidence = self.observed_catalog()
        live = self.receipt(admission.LIVE_KIND)
        catalog["generated_at"] = "2026-07-21T00:05:00Z"
        evidence["observation_time"] = "2026-07-21T09:05:00+09:00"
        self.bind_catalog_bytes(catalog, evidence)
        self.validate_pre_publication([catalog, live])  # exactly 24 hours
        for timestamp, error in (
            ("2026-07-21T00:04:59Z", "stale"),
            ("2026-07-22T00:05:01Z", "future"),
            ("2026-07-21T00:05:01Z", "does not match"),
        ):
            with self.subTest(timestamp=timestamp):
                evidence["observation_time"] = timestamp
                self.bind_catalog_bytes(catalog, evidence)
                with self.assertRaisesRegex(ValueError, f"Data observation_time.*{error}"):
                    self.validate_pre_publication([catalog, live])

    def test_pre_publication_rejects_invalid_data_provenance_bindings_and_digests(self) -> None:
        catalog, evidence = self.observed_catalog()
        live = self.receipt(admission.LIVE_KIND)
        for field, replacement, error in (
            ("provenance", {"kind": "synthetic_fixture", "observed_provider_evidence": False}, "synthetic"),
            ("collector", {"revision": "b" * 40}, "producer revision"),
            ("registry_baseline", {**evidence["registry_baseline"], "sha256": "b" * 64}, "Registry baseline"),
            ("registry_baseline", {**evidence["registry_baseline"], "reference": "prior/manifest.json"}, "Registry baseline"),
            ("outcome", "material_change", "outcome"),
            ("collection", {"state": "failure"}, "outcome"),
            ("receipt_sha256", "b" * 64, "canonical receipt digest"),
            ("candidate", None, "candidate binding"),
            ("full_diff", None, "full_diff binding"),
        ):
            with self.subTest(field=field):
                self.bind_catalog_bytes(catalog, {**evidence, field: replacement}, sign=field != "receipt_sha256")
                with self.assertRaisesRegex(ValueError, error):
                    self.validate_pre_publication([catalog, live])
        for raw, marker in (
            (b'not JSON: serviceKey=PRIVATE_TEST_VALUE', "PRIVATE_TEST_VALUE"),
            (b'{"identity":"PRIVATE_TEST_VALUE"}', "PRIVATE_TEST_VALUE"),
            (b'{"duplicate":1,"duplicate":2}', "duplicate"),
        ):
            with self.subTest(raw=raw):
                self.bind_catalog_bytes(catalog, raw)
                with self.assertRaisesRegex(ValueError, "redacted UTF-8 JSON") as error:
                    self.validate_pre_publication([catalog, live])
                self.assertNotIn(marker, str(error.exception))

    def test_pre_publication_requires_exact_data_candidate_and_full_diff_bytes(self) -> None:
        catalog, _ = self.observed_catalog()
        live = self.receipt(admission.LIVE_KIND)
        for arguments, error in (
            ({"candidate_path": None}, "requires Data candidate and full-diff"),
            ({"full_diff_path": None}, "requires Data candidate and full-diff"),
            ({"candidate_path": "not-present.json"}, "candidate artifact"),
            ({"full_diff_path": "../outside.json"}, "full_diff artifact"),
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaisesRegex(ValueError, error):
                    self.validate_pre_publication([catalog, live], **arguments)
        for filename, field in (("candidate.json", "candidate"), ("full-diff.json", "full_diff")):
            with self.subTest(filename=filename):
                path = self.data_root / filename
                exact = path.read_bytes()
                path.write_bytes(exact + b" ")
                with self.assertRaisesRegex(ValueError, f"{field} digest"):
                    self.validate_pre_publication([catalog, live])
                path.write_bytes(exact)
        outside = self.root / "outside.json"
        outside.write_bytes((self.data_root / "candidate.json").read_bytes())
        (self.data_root / "escape.json").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "candidate artifact"):
            self.validate_pre_publication([catalog, live], candidate_path="escape.json")

    def material_catalog(self, count: int = 1) -> tuple[dict, dict, dict, dict]:
        envelope, receipt = self.observed_catalog()
        prior = receipt["catalog_inputs"]["previous_normalized_candidate_sha256"]
        metadata = dict.fromkeys((
            "title", "list_title", "organization_name", "department_name", "operation_name",
            "operation_url", "endpoint_url", "api_type", "data_format", "is_charged",
            "is_deleted", "register_status", "source_created_at", "source_updated_at",
        ))
        metadata.update(title="공개 카탈로그", operation_url="https://example.invalid/docs?lang=ko",
                        endpoint_url="https://api.example.invalid/v1/items?page=1")
        fingerprint = hashlib.sha256(json.dumps(
            metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        records = [
            {**metadata, "provider": "data_go_kr", "list_id": f"{i:04}", "operation_id": "items",
             "key": f"data_go_kr:{i:04}:items", "catalog_fingerprint": fingerprint}
            for i in range(count)
        ]
        candidate = {"schema_version": "datapan.catalog-candidate.v1", "provenance": "fixture", "records": records}
        current = self.write_data_artifact(self.data_root / "candidate.json", candidate)
        changes = [
            {"key": record["key"], "change_type": "new", "previous_fingerprint": None,
             "current_fingerprint": fingerprint, "changed_fields": []}
            for record in records
        ]
        inputs = {"previous_normalized_candidate_sha256": prior, "current_normalized_candidate_sha256": current}
        diff = {"schema_version": "datapan.catalog-full-diff.v1", **inputs, "changes": changes}
        envelope["outcome"] = receipt["outcome"] = "material_change"
        receipt.update(
            counts={"previous_records": 0, "current_records": count, "changes": count},
            catalog_inputs=inputs,
            candidate={"sha256": current, "record_count": count},
            full_diff={
                "sha256": self.write_data_artifact(self.data_root / "full-diff.json", diff),
                "change_count": count,
                "summary": {"counts": {"new": count, "changed": 0, "deleted": 0, "unchanged": 0},
                            "changes": changes[:100]},
            },
        )
        self.bind_catalog_bytes(envelope, receipt)
        return envelope, receipt, candidate, diff

    def test_pre_publication_validates_material_catalog_and_bounded_summary(self) -> None:
        catalog, evidence, _, diff = self.material_catalog(101)
        live = self.receipt(admission.LIVE_KIND)
        self.validate_pre_publication([catalog, live])
        # Even an entry beyond the receipt's bounded summary is validated.
        for changes, message in (
            ([*diff["changes"][:100], {**diff["changes"][100], "current_fingerprint": "0" * 64}], "semantics"),
            ([*diff["changes"][:100], {**diff["changes"][100], "changed_fields": ["token=TEST_MARKER"]}], "safe, canonical"),
        ):
            with self.subTest(message=message):
                updated = {**diff, "changes": changes}
                evidence["full_diff"]["sha256"] = self.write_data_artifact(self.data_root / "full-diff.json", updated)
                self.bind_catalog_bytes(catalog, evidence)
                with self.assertRaisesRegex(ValueError, message) as error:
                    self.validate_pre_publication([catalog, live])
                self.assertNotIn("TEST_MARKER", str(error.exception))

    def test_pre_publication_rejects_resigned_invalid_receipt_contract_fields(self) -> None:
        catalog, evidence, _, _ = self.material_catalog()
        live = self.receipt(admission.LIVE_KIND)
        mutations = (
            ((), "extra", {}, "receipt has invalid fields"),
            (("counts",), "previous_records", True, "integer counts"),
            (("counts",), "previous_records", 1, "reconcile previous"),
            (("counts",), "unmeasured", 0, "counts has invalid fields"),
            (("catalog_inputs",), "previous_normalized_candidate_sha256", "x", "require SHA-256"),
            (("catalog_inputs",), "current_normalized_candidate_sha256", "b" * 64, "does not match candidate"),
            (("candidate",), "record_count", True, "candidate count"),
            (("full_diff",), "extra", "opaque", "full_diff binding has invalid fields"),
            (("full_diff", "summary"), "changes", [], "summary does not match change count"),
            (("full_diff", "summary", "counts"), "new", True, "integer counts"),
            (("full_diff", "summary", "counts"), "deleted", 1, "summary does not match change count"),
            (("full_diff", "summary", "changes", 0), "key", "https://example.invalid/", "redacted UTF-8 JSON"),
            (("full_diff", "summary", "changes", 0), "extra", "opaque", "summary change has invalid fields"),
        )
        for path, field, value, message in mutations:
            with self.subTest(path=path, field=field, message=message):
                mutated = copy.deepcopy(evidence)
                target = mutated
                for part in path:
                    target = target[part]
                target[field] = value
                self.bind_catalog_bytes(catalog, mutated)
                with self.assertRaisesRegex(ValueError, message):
                    self.validate_pre_publication([catalog, live])

    def test_pre_publication_rejects_malformed_artifacts_even_with_matching_digests(self) -> None:
        for name, relative in (("candidate", "candidate.json"), ("full_diff", "full-diff.json")):
            for value in (b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":1e999}', b'{ "x":1}', b'{}\n\n',
                          b'{"raw_metadata":{"redacted":true}}', b'{"x":"token=TEST_MARKER"}', b'{}'):
                with self.subTest(name=name, value=value):
                    catalog, evidence, _, _ = self.material_catalog()
                    live = self.receipt(admission.LIVE_KIND)
                    (self.data_root / relative).write_bytes(value)
                    digest = hashlib.sha256(value.removesuffix(b"\n")).hexdigest()
                    evidence[name]["sha256"] = digest
                    if name == "candidate":
                        evidence["catalog_inputs"]["current_normalized_candidate_sha256"] = digest
                    self.bind_catalog_bytes(catalog, evidence)
                    with self.assertRaisesRegex(ValueError, rf"Data {name}.*(?:safe, canonical|invalid fields)") as error:
                        self.validate_pre_publication([catalog, live])
                    self.assertNotIn("TEST_MARKER", str(error.exception))

    def test_pre_publication_rejects_sensitive_candidate_urls_and_bad_fingerprints(self) -> None:
        for field, value, message in (
            ("endpoint_url", "https://example.invalid/?%2574oken=TEST_MARKER", "safe, canonical"),
            ("operation_url", "https://someone:TEST_MARKER@example.invalid/", "safe, canonical"),
            ("catalog_fingerprint", "0" * 64, "fingerprint"),
        ):
            with self.subTest(field=field, message=message):
                catalog, evidence, candidate, _ = self.material_catalog()
                candidate["records"][0][field] = value
                digest = self.write_data_artifact(self.data_root / "candidate.json", candidate)
                evidence["candidate"]["sha256"] = evidence["catalog_inputs"]["current_normalized_candidate_sha256"] = digest
                self.bind_catalog_bytes(catalog, evidence)
                with self.assertRaisesRegex(ValueError, message) as error:
                    self.validate_pre_publication([catalog, self.receipt(admission.LIVE_KIND)])
                self.assertNotIn("TEST_MARKER", str(error.exception))

    def test_pre_publication_rejects_hard_links_to_each_producer_artifact(self) -> None:
        catalog, _ = self.observed_catalog()
        live = self.receipt(admission.LIVE_KIND)
        for path in (self.data_root / catalog["producer"]["receipt_path"], self.data_root / "candidate.json",
                     self.data_root / "full-diff.json", self.aggregate_path):
            with self.subTest(name=path.name):
                link = self.root / "hard-link.json"
                os.link(path, link)
                try:
                    with self.assertRaisesRegex(ValueError, "without hard links"):
                        self.validate_pre_publication([catalog, live])
                finally:
                    link.unlink()

    def test_pre_publication_pair_checks_health_age(self) -> None:
        catalog, _ = self.observed_catalog()
        live = self.receipt(admission.LIVE_KIND)
        aggregate = admission.load_json(self.aggregate_path)
        aggregate["shards"][0]["observed_at"] = "2026-07-21T23:59:00Z"
        self.aggregate_path.write_text(json.dumps(aggregate), encoding="utf-8")
        live["producer"]["aggregate_sha256"] = live["producer"]["receipt_sha256"] = admission.file_digest(self.aggregate_path)
        live["receipt_digest"] = admission.canonical_digest(live)
        self.validate_pre_publication([catalog, live], admitted_at="2026-07-22T00:09:00Z")
        with self.assertRaisesRegex(ValueError, "shard observation is stale"):
            self.validate_pre_publication([catalog, live], admitted_at="2026-07-22T00:09:01Z")

    def test_pre_publication_requires_exact_health_redaction_assertions(self) -> None:
        catalog, _ = self.observed_catalog()
        live = self.receipt(admission.LIVE_KIND)
        complete = admission.load_json(self.aggregate_path)
        expected = complete["redaction"]
        for redaction in ({}, {"unexpected": True}, {**expected, "extra": True},
                          {key: value for key, value in expected.items() if key != "user_identity_removed"}):
            with self.subTest(fields=redaction.keys()):
                aggregate = copy.deepcopy(complete)
                aggregate["redaction"] = redaction
                for shard in aggregate["shards"]:
                    shard["redaction"] = redaction
                self.aggregate_path.write_text(json.dumps(aggregate), encoding="utf-8")
                digest = admission.file_digest(self.aggregate_path)
                live["producer"].update(aggregate_sha256=digest, receipt_sha256=digest)
                live["receipt_digest"] = admission.canonical_digest(live)
                with self.assertRaisesRegex(ValueError, "redaction assertions"):
                    self.validate_pre_publication([catalog, live])

    def test_pre_publication_rejects_historical_data_scope_only_in_strict_mode(self) -> None:
        catalog, evidence = self.observed_catalog()
        catalog["scope"]["provider"] = "data.go.kr"
        self.bind_catalog_bytes(catalog, evidence)
        self.validate(catalog)
        with self.assertRaisesRegex(ValueError, "scope.provider"):
            self.validate_pre_publication([catalog, self.receipt(admission.LIVE_KIND)])

    def test_pre_publication_empty_snapshots_require_matching_normalized_digests(self) -> None:
        catalog, evidence = self.observed_catalog()
        evidence["catalog_inputs"]["previous_normalized_candidate_sha256"] = "f" * 64
        evidence["full_diff"]["sha256"] = self.write_data_artifact(self.data_root / "full-diff.json", {
            "schema_version": "datapan.catalog-full-diff.v1", **evidence["catalog_inputs"], "changes": [],
        })
        self.bind_catalog_bytes(catalog, evidence)
        with self.assertRaisesRegex(ValueError, "empty normalized candidates"):
            self.validate_pre_publication([catalog, self.receipt(admission.LIVE_KIND)])

    def test_pre_publication_nonempty_no_change_allows_nonfingerprinted_metadata_diff(self) -> None:
        catalog, evidence, candidate, _ = self.material_catalog()
        candidate["records"][0]["operation_id"] = None
        candidate["records"][0]["operation_url"] = "items"
        record = candidate["records"][0]
        fingerprint_fields = {field: record[field] for field in admission.DATA_FINGERPRINT_FIELDS}
        record["catalog_fingerprint"] = hashlib.sha256(admission.canonical_json(fingerprint_fields)).hexdigest()
        previous = self.write_data_artifact(self.data_root / "previous.json", candidate)
        record["operation_id"] = "items"  # Same identity and fingerprint, different candidate bytes.
        current = self.write_data_artifact(self.data_root / "candidate.json", candidate)
        self.assertNotEqual(previous, current)
        inputs = {"previous_normalized_candidate_sha256": previous, "current_normalized_candidate_sha256": current}
        catalog["outcome"] = evidence["outcome"] = "no_change"
        evidence.update(
            catalog_inputs=inputs, counts={"previous_records": 1, "current_records": 1, "changes": 0},
            candidate={"sha256": current, "record_count": 1},
            full_diff={"sha256": self.write_data_artifact(self.data_root / "full-diff.json", {
                "schema_version": "datapan.catalog-full-diff.v1", **inputs, "changes": [],
            }), "change_count": 0, "summary": {
                "counts": {"new": 0, "changed": 0, "deleted": 0, "unchanged": 0}, "changes": [],
            }},
        )
        self.bind_catalog_bytes(catalog, evidence)
        self.validate_pre_publication([catalog, self.receipt(admission.LIVE_KIND)])

    def test_json_inputs_reject_duplicate_and_nonfinite_values(self) -> None:
        path = self.root / "bad-input.json"
        for raw in (b'{"x":{"y":0,"y":1}}', b'{"x":Infinity}', b'{"x":-Infinity}', b'{"x":NaN}', b'{"x":1e999}'):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                with self.assertRaisesRegex(ValueError, "unambiguous UTF-8 JSON"):
                    admission.load_json(path)

    def test_strict_cli_checks_native_manifest_and_both_data_artifacts(self) -> None:
        catalog, _ = self.observed_catalog()
        live = self.receipt(admission.LIVE_KIND)
        inputs = []
        for name, receipt in (("catalog", catalog), ("live", live)):
            path = self.root / f"{name}.json"
            path.write_text(json.dumps(receipt), encoding="utf-8")
            inputs.append(str(path))
        command = [
            sys.executable, str(ROOT / "scripts" / "validate-release-admission-receipts.py"),
            "--manifest", str(self.manifest_path),
            "--policy", str(self.policy_path),
            "--require-pre-publication", "--admission-time", "2026-07-22T00:09:59Z",
            "--producer-artifact-root", f"StatPan/datapan-data={self.data_root}",
            "--producer-artifact-root", f"StatPan/datapan-health={self.artifact_roots['StatPan/datapan-health']}",
            *inputs,
        ]
        paths = ["--data-candidate-path", "candidate.json", "--data-full-diff-path", "full-diff.json"]
        result = subprocess.run(command + paths, cwd=ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("receipts=2", result.stdout)
        missing = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("requires Data candidate and full-diff", missing.stderr)
        (self.root / "data" / "registry.json").write_bytes(b"{}\n")
        drift = subprocess.run(command + paths, cwd=ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(drift.returncode, 1)
        self.assertIn("manifest artifact digest mismatch", drift.stderr)

    def test_checked_in_pre_publication_fixture_packet_is_not_live_evidence(self) -> None:
        fixture_root = pathlib.Path("tests/fixtures/release-admission")
        command = [
            sys.executable,
            str(ROOT / "scripts" / "validate-release-admission-receipts.py"),
            "--manifest",
            str(fixture_root / "manifest.json"),
            "--check-manifest-artifacts",
            "--require-pre-publication",
            "--admission-time",
            "2026-07-22T00:05:00Z",
            "--producer-artifact-root",
            f"StatPan/datapan-data={fixture_root / 'producer-artifacts' / 'datapan-data'}",
            "--producer-artifact-root",
            f"StatPan/datapan-health={fixture_root / 'producer-artifacts' / 'datapan-health'}",
            str(fixture_root / "catalog-observation.json"),
        ]
        historical = subprocess.run(
            [*command, str(fixture_root / "health-live-observation.json")],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(historical.returncode, 1)
        self.assertIn("scope.provider", historical.stderr)

        generic_substitution = subprocess.run(
            [*command, str(fixture_root / "runtime-freshness-shard-0.json")],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(generic_substitution.returncode, 1)
        self.assertIn("catalog_observation", generic_substitution.stderr)
        self.assertIn("health_live_observation", generic_substitution.stderr)

    def test_live_release_rejects_partial_mismatched_or_unsafe_evidence(self) -> None:
        live = self.receipt(admission.LIVE_KIND)
        aggregate = json.loads(self.aggregate_path.read_text(encoding="utf-8"))
        aggregate["shards"][2]["receipt_available"] = False
        self.aggregate_path.write_text(json.dumps(aggregate), encoding="utf-8")
        live["producer"]["aggregate_sha256"] = admission.file_digest(self.aggregate_path)
        live["producer"]["receipt_sha256"] = live["producer"]["aggregate_sha256"]
        live["receipt_digest"] = admission.canonical_digest(live)
        with self.assertRaisesRegex(ValueError, "unavailable or incomplete"):
            self.validate(live)
        live = self.receipt(admission.LIVE_KIND)
        live["producer"]["receipt_path"] = "receipts/health_live_observation.json"
        live["producer"]["receipt_sha256"] = admission.file_digest(self.artifact_roots["StatPan/datapan-health"] / "receipts" / "health_live_observation.json")
        live["receipt_digest"] = admission.canonical_digest(live)
        with self.assertRaisesRegex(ValueError, "complete aggregate"):
            self.validate(live)
        live = self.receipt(admission.LIVE_KIND)
        live["redaction"]["secret_values_present"] = True
        live["receipt_digest"] = admission.canonical_digest(live)
        with self.assertRaisesRegex(ValueError, "schema validation"):
            self.validate(live)

    def test_fresh_outer_envelope_cannot_rewrap_stale_health_aggregate_or_shards(self) -> None:
        live = self.receipt(admission.LIVE_KIND)
        stale_fixture = ROOT / "tests" / "fixtures" / "release-admission" / "producer-artifacts" / "datapan-health" / "runs" / "stale-live-rewrap.json"
        aggregate = json.loads(stale_fixture.read_text(encoding="utf-8"))
        aggregate["registry"].update({"manifest_sha256": live["registry"]["manifest_sha256"], "source_sha256": live["registry"]["source_sha256"], "policy_sha256": live["registry"]["policy_sha256"]})
        for shard in aggregate["shards"]:
            shard["manifest_sha256"] = live["registry"]["manifest_sha256"]
            shard["policy_sha256"] = live["registry"]["policy_sha256"]
        self.aggregate_path.write_text(json.dumps(aggregate), encoding="utf-8")
        fresh_outer = "2026-07-22T00:04:59Z"
        live["generated_at"] = fresh_outer
        live["live_execution"]["run_id"] = aggregate["run"]["run_id"]
        live["producer"]["aggregate_sha256"] = admission.file_digest(self.aggregate_path)
        live["producer"]["receipt_sha256"] = live["producer"]["aggregate_sha256"]
        live["receipt_digest"] = admission.canonical_digest(live)
        with self.assertRaisesRegex(ValueError, "aggregate completion is stale"):
            self.validate(live, admission_time="2026-07-22T00:05:00Z")

    def test_live_release_rejects_future_and_stale_shard_observation_times(self) -> None:
        live = self.receipt(admission.LIVE_KIND)
        aggregate = json.loads(self.aggregate_path.read_text(encoding="utf-8"))
        aggregate["shards"][0]["observed_at"] = "2026-07-22T00:06:00Z"
        self.aggregate_path.write_text(json.dumps(aggregate), encoding="utf-8")
        live["producer"]["aggregate_sha256"] = admission.file_digest(self.aggregate_path)
        live["producer"]["receipt_sha256"] = live["producer"]["aggregate_sha256"]
        live["receipt_digest"] = admission.canonical_digest(live)
        with self.assertRaisesRegex(ValueError, "shard observation is in the future"):
            self.validate(live)
        live = self.receipt(admission.LIVE_KIND)
        aggregate = json.loads(self.aggregate_path.read_text(encoding="utf-8"))
        aggregate["run"]["started_at"] = "2026-07-21T23:40:00Z"
        aggregate["shards"][0]["observed_at"] = "2026-07-21T23:49:59Z"
        self.aggregate_path.write_text(json.dumps(aggregate), encoding="utf-8")
        live["producer"]["aggregate_sha256"] = admission.file_digest(self.aggregate_path)
        live["producer"]["receipt_sha256"] = live["producer"]["aggregate_sha256"]
        live["receipt_digest"] = admission.canonical_digest(live)
        with self.assertRaisesRegex(ValueError, "shard observation is stale"):
            self.validate(live)

    def test_generic_runtime_shard_does_not_gain_live_timestamp_requirement(self) -> None:
        runtime = self.receipt(admission.RUNTIME_KIND, shard=0)
        aggregate = json.loads(self.aggregate_path.read_text(encoding="utf-8"))
        aggregate["run"].pop("started_at")
        aggregate["run"].pop("completed_at")
        for shard in aggregate["shards"]:
            shard.pop("observed_at")
        self.aggregate_path.write_text(json.dumps(aggregate), encoding="utf-8")
        runtime["producer"]["aggregate_sha256"] = admission.file_digest(self.aggregate_path)
        runtime["receipt_digest"] = admission.canonical_digest(runtime)
        self.validate(runtime)


if __name__ == "__main__":
    unittest.main()
