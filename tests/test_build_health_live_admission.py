"""Tiny synthetic #141 exports; no fixtures are eligible for admission outside these tests."""

import copy
import io
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location("build_health_live_admission", ROOT / "scripts/build-health-live-admission.py")
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)

STARTED = "2026-12-13T12:00:00.123456788Z"
OBSERVED = "2026-12-13T12:00:00.123456789Z"
COMPLETED = "2026-12-13T12:00:08.123456789Z"
ADMITTED = "2026-12-13T12:10:00.123456789Z"
CANDIDATE = "c" * 40
PRODUCER = "a" * 40
RUN_ID = "health-run-gha-8675309-1"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value, *, canonical=False):
    return json.dumps(value, ensure_ascii=False, sort_keys=canonical, separators=(",", ":")).encode()


def write(root, relative, raw):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


class HealthLiveBuilderTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.candidate = Path(temp.name) / "candidate"
        self.health = Path(temp.name) / "health"
        self.aggregate_path = self.health / f"runs/{RUN_ID}.json"
        source = write(self.candidate, builder.SOURCE, b'{"synthetic":true}\n')
        policy = write(self.candidate, builder.POLICY, (ROOT / builder.POLICY).read_bytes())
        self.selection = {
            "selection_id": "data-go-kr-gateway-eight-shard-v1",
            "members": [{"operation_id": f"hrop-{index:08d}", "dataset_id": f"synthetic-{index}",
                         "operation_name": f"합성 {index}"} for index in range(8)],
            "execution": {"request_budget": 1, "timeout_ceiling_ms": 10000, "safe_parameters": [
                {"name": "pageNo", "strategy": "bounded_integer", "minimum": 1, "maximum": 1},
                {"name": "numOfRows", "strategy": "bounded_integer", "minimum": 1, "maximum": 1},
            ]},
        }
        selection = write(self.candidate, builder.SELECTION, encode(self.selection))
        self.manifest = {
            "schema_version": "datapan.release-manifest.v1", "source_registry": builder.SOURCE,
            "artifact_count": 2, "artifacts": [
                {"path": builder.SOURCE, "kind": "registry", "bytes": len(source), "sha256": sha(source)},
                {"path": builder.PLAN, "kind": "verification_plan",
                 "schema": "https://schemas.datapan.dev/datapan.health-runtime-observation-plan.v1.schema.json"},
            ],
        }
        binding = builder.admission.health_plan_manifest_binding(self.manifest)
        self.plan = {
            "schema_version": "datapan.health-runtime-observation-plan.v1", "generated_at": STARTED,
            "authority": "datapan-registry", "registry_revision": "d" * 40,
            "source_registry": {"path": builder.SOURCE, "sha256": sha(source)},
            "manifest_binding": {"path": builder.MANIFEST, "sha256": binding, "excluded_fields": ["bytes", "sha256"]},
            "selection_policy": {"path": builder.SELECTION, "sha256": sha(selection),
                                 "selection_id": self.selection["selection_id"]},
            "summary": {"shards": 8, "members": 8}, "shards": [],
        }
        for index in range(8):
            members = [{
                **self.selection["members"][index],
                "upstream_operation_seq": str(index), "cli_operation_key": f"{index:064x}",
                "endpoint": {"host": "apis.data.go.kr", "path": "/synthetic"},
                "credential_requirement": {"required": True, "type": "service_key", "scope": "operation"},
                "execution": copy.deepcopy(self.selection["execution"]),
            }]
            self.plan["shards"].append({"index": index, "operation_count": 1, "members": members,
                                        "membership_digest": sha(encode(members, canonical=True))})
        manifest_sha = self.write_manifest_plan()
        self.aggregate = {
            "schema_version": "datapan.health-bounded-observation-run.v1",
            "producer": {"repository": builder.REPOSITORY, "revision": PRODUCER},
            "registry": {"source_revision": CANDIDATE, "source_sha256": sha(source),
                         "manifest_sha256": manifest_sha, "policy_sha256": sha(policy)},
            "run": {"run_id": RUN_ID, "started_at": STARTED, "completed_at": COMPLETED, "shard_count": 8,
                    "batch_size": 1, "max_parallel": 1, "timeout_ms": 10000},
            "shards": [], "aggregate": {"completeness": "complete", "terminal_state": "verified", "timed_out": False},
            "redaction": dict(builder.REDACTION),
        }
        for index in range(8):
            path = f"shards/{index}/receipt.json"
            # Exact receipt layout in Health's canonicalObservationShardArtifact.
            raw = (f'{{"schema_version":"datapan.health-bounded-observation-shard.v1","shard_index":{index},'
                   '"terminal_state":"verified","redaction":"complete"}\n').encode()
            write(self.health, path, raw)
            self.aggregate["shards"].append({
                "index": index, "shard_digest": self.plan["shards"][index]["membership_digest"],
                "scope": dict(builder.admission.RUNTIME_SCOPE), "manifest_sha256": manifest_sha, "policy_sha256": sha(policy),
                "terminal_state": "verified", "completed": True, "receipt_available": True,
                "receipt_path": path, "receipt_sha256": sha(raw), "observed_at": OBSERVED,
                "redaction": dict(builder.REDACTION),
            })
        self.kwargs = dict(candidate_root=self.candidate, health_root=self.health, candidate_revision=CANDIDATE,
                           producer_revision=PRODUCER, run_id=RUN_ID, admission_time=ADMITTED,
                           aggregate_sha256=self.write_aggregate())

    def write_manifest_plan(self):
        raw = write(self.candidate, builder.PLAN, encode(self.plan))
        self.manifest["artifacts"][1].update(bytes=len(raw), sha256=sha(raw))
        return sha(write(self.candidate, builder.MANIFEST, encode(self.manifest)))

    def rebind_candidate_and_reject(self, regex):
        # Recompute every affected digest so byte checks alone cannot reject the case.
        selection = write(self.candidate, builder.SELECTION, encode(self.selection))
        self.plan["selection_policy"]["sha256"] = sha(selection)
        for shard, mapped in zip(self.plan["shards"], self.aggregate["shards"], strict=True):
            shard["membership_digest"] = mapped["shard_digest"] = sha(encode(shard["members"], canonical=True))
        manifest_sha = self.write_manifest_plan()
        self.aggregate["registry"]["manifest_sha256"] = manifest_sha
        for mapped in self.aggregate["shards"]:
            mapped["manifest_sha256"] = manifest_sha
        self.reject_rehashed(regex)

    def write_aggregate(self, raw=None):
        raw = raw if raw is not None else encode(self.aggregate) + b"\n"
        return sha(write(self.health, f"runs/{RUN_ID}.json", raw))

    def build(self, **kwargs):
        return builder.build_envelope(**(self.kwargs | kwargs))

    def reject_rehashed(self, regex):
        with self.assertRaisesRegex(ValueError, regex):
            self.build(aggregate_sha256=self.write_aggregate())

    def test_exact_envelope_validated_without_standalone_release(self):
        with patch.object(builder.admission, "validate_receipt", wraps=builder.admission.validate_receipt) as validate:
            receipt = self.build()
        validate.assert_called_once()
        self.assertEqual(receipt["receipt_kind"], "health_live_observation")
        self.assertEqual(receipt["generated_at"], COMPLETED)
        self.assertEqual(receipt["outcome"], self.aggregate["aggregate"]["terminal_state"])
        self.assertEqual(receipt["producer"]["receipt_sha256"], sha(self.aggregate_path.read_bytes()))
        self.assertEqual(receipt["producer"]["aggregate_path"], receipt["producer"]["receipt_path"])
        self.assertEqual(receipt["live_execution"]["per_operation_timeout_seconds"], 10)
        self.assertNotIn("execution", receipt)
        self.assertEqual(receipt["receipt_digest"], builder.admission.canonical_digest(receipt))

    def test_candidate_root_dot_matches_shared_pre_publication_paths(self):
        with chdir(self.candidate):
            receipt = self.build(candidate_root=Path("."))
        self.assertEqual(receipt["registry"]["manifest_path"], "manifest.json")
        self.assertEqual(receipt["registry"]["policy_path"], "policy/release-receipt-admission.json")

    def test_cli_prints_only_validated_json_and_suppresses_rejected_values(self):
        args = ["build-health-live-admission.py"]
        for key, value in self.kwargs.items():
            args.extend(("--" + key.replace("_", "-"), str(value)))
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(builder.main(), 0)
        self.assertEqual(json.loads(output.getvalue()), self.build())
        self.assertEqual(errors.getvalue(), "")

        self.aggregate["raw_response"] = "PRIVATE_FIXTURE_VALUE"
        args[args.index("--aggregate-sha256") + 1] = self.write_aggregate()
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(builder.main(), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("unexpected Health live export shape", errors.getvalue())
        self.assertNotIn("PRIVATE_FIXTURE_VALUE", errors.getvalue())

    def test_independent_identity_and_raw_digest(self):
        for overrides, message in (
            ({"producer_revision": "b" * 40}, "expected revision"),
            ({"candidate_revision": "e" * 40}, "trusted candidate"),
            ({"run_id": "health-run-gha-8675309-2"}, "first-attempt"),
            ({"run_id": "../traversal"}, "first-attempt"),
            ({"run_id": "health-run-gha-8675310-1"}, "cannot read"),
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, message):
                self.build(**overrides)
        self.aggregate_path.write_bytes(self.aggregate_path.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "aggregate digest"):
            self.build()

    def test_stale_or_future_observation_including_nanoseconds(self):
        self.build(admission_time="2026-12-13T12:09:59.123456789Z")  # 599s
        for time, error in (
            ("2026-12-13T12:10:00.123456790Z", "shard observation is stale"),
            ("2026-12-13T12:10:01.123456789Z", "shard observation is stale"),  # 601s
            ("2026-12-13T12:00:08.123456788Z", "completion is stale or in the future"),
            ("2026-12-13 12:10:00Z", "RFC3339"),
        ):
            with self.subTest(time=time), self.assertRaisesRegex(ValueError, error):
                self.build(admission_time=time)
        self.aggregate["shards"][7]["observed_at"] = "2026-12-13T12:00:08.123456790Z"
        self.reject_rehashed("outside the run")

    def test_missing_or_tampered_last_shard(self):
        relative = self.aggregate["shards"][7]["receipt_path"]
        raw = (self.health / relative).read_bytes()
        write(self.health, relative, raw + b" ")
        self.reject_rehashed("shard digest")
        self.aggregate["shards"][7]["receipt_sha256"] = sha(raw + b" ")
        self.reject_rehashed("shard bytes do not declare")
        wrong_payload = raw.replace(b'verified', b'unknown')
        write(self.health, relative, wrong_payload)
        self.aggregate["shards"][7]["receipt_sha256"] = sha(wrong_payload)
        self.reject_rehashed("shard bytes do not declare")
        (self.health / relative).unlink()
        self.reject_rehashed("cannot read")

    def test_failure_missing_declarations_and_secret_bearing_fields(self):
        original = copy.deepcopy(self.aggregate)
        for scope, key, value, remove, error in (
            ("summary", "terminal_state", "unknown", False, "not complete and verified"),
            ("shard", "terminal_state", "failed", False, "not complete and verified"),
            ("shard", "receipt_available", False, False, "not complete and verified"),
            ("shard", "timed_out", True, False, "not complete and verified"),
            ("run", "batch_size", 100, False, "bounds"),
            ("redaction", "raw_provider_urls_removed", 1, False, "redaction declarations"),
            ("redaction", "raw_provider_urls_removed", None, True, "redaction declarations"),
            ("shard", "observed_at", None, True, "mapping shape"),
            ("shard", "service_key", "fake-secret", False, "mapping shape"),
        ):
            with self.subTest(scope=scope, key=key, value=value):
                self.aggregate = copy.deepcopy(original)
                target = {"summary": self.aggregate["aggregate"], "shard": self.aggregate["shards"][7],
                          "run": self.aggregate["run"], "redaction": self.aggregate["redaction"]}[scope]
                if remove:
                    del target[key]
                else:
                    target[key] = value
                self.reject_rehashed(error)
        raw = encode(original).replace(b'{"schema_version":', b'{"schema_version":"duplicate","schema_version":', 1)
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            self.build(aggregate_sha256=self.write_aggregate(raw))

    def test_shard_mapping_coverage_and_binding(self):
        original = copy.deepcopy(self.aggregate["shards"])
        for key, value, error in (
            ("index", 0, "indexes"), ("index", True, "indexes"),
            ("receipt_path", "shards/6/receipt.json", "path"),
            ("receipt_path", "shards/7/../7/receipt.json", "path"),
            ("shard_digest", "b" * 64, "membership"), ("policy_sha256", "b" * 64, "Registry binding"),
        ):
            with self.subTest(key=key, value=value):
                self.aggregate["shards"] = copy.deepcopy(original)
                self.aggregate["shards"][7][key] = value
                self.reject_rehashed(error)
        self.aggregate["shards"] = original[:7]
        self.reject_rehashed("all eight")

    def test_paths_reject_links_and_special_files(self):
        path = self.health / self.aggregate["shards"][7]["receipt_path"]
        alias = path.with_name("alias.json")
        path.rename(alias)
        path.symlink_to(alias)
        with self.assertRaisesRegex(ValueError, "cannot read"):
            self.build()
        path.unlink()
        os.link(alias, path)
        with self.assertRaisesRegex(ValueError, "single-link"):
            self.build()
        path.unlink()
        os.mkfifo(path)
        with self.assertRaisesRegex(ValueError, "regular single-link"):
            self.build()
        path.unlink()
        alias.rename(path)
        moved = path.parent.with_name("moved")
        path.parent.rename(moved)
        path.parent.symlink_to(moved, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "cannot read"):
            self.build()

    def test_rebound_policy_requires_all_members_in_plan_order(self):
        original = self.selection["members"]
        for members, error in (
            (None, "selection policy members"),
            (original[:-1], "must contain eight members"),
            (original[:-2] + original[-2:][::-1], "ordered selection policy"),
            (original[:-1] + [original[-1] | {"dataset_id": 7}], "ordered selection policy"),
            (original[:-1] + [{"dataset_id": "synthetic-7", "operation_id": "hrop-00000007"}],
             "ordered selection policy"),
        ):
            with self.subTest(error=error, members=members):
                self.selection["members"] = members
                self.rebind_candidate_and_reject(error)

    def test_rebound_plan_member_must_match_each_selected_identity_field(self):
        member = self.plan["shards"][-1]["members"][0]
        for key, wrong in (("dataset_id", "not-selected"), ("operation_name", "다른 작업"),
                           ("operation_id", "hrop-00000099")):
            with self.subTest(key=key), patch.dict(member, {key: wrong}):
                self.rebind_candidate_and_reject("ordered selection policy")

    def test_rebound_execution_must_match_in_last_shard(self):
        execution = self.plan["shards"][-1]["members"][0]["execution"]
        parameters = execution["safe_parameters"]
        with patch.dict(execution, {"safe_parameters": parameters[::-1]}):
            self.rebind_candidate_and_reject("member execution does not match")
        with patch.dict(parameters[-1], {"maximum": 2}):
            self.rebind_candidate_and_reject("member execution does not match")

    def test_rebound_execution_and_counts_require_exact_integer_types(self):
        selected = self.selection["execution"]
        shard = self.plan["shards"][-1]
        execution = shard["members"][0]["execution"]
        for target, key, wrong, error in (
            (selected, "request_budget", True, "selection policy execution: invalid execution bounds"),
            (selected, "timeout_ceiling_ms", 10000.0, "selection policy execution: invalid execution bounds"),
            (execution, "timeout_ceiling_ms", 10000.0, "plan member execution: invalid execution bounds"),
            (selected["safe_parameters"][0], "minimum", True, "selection policy execution: invalid safe parameter"),
            (execution["safe_parameters"][0], "maximum", 1.0, "plan member execution: invalid safe parameter"),
            (shard, "operation_count", 1.0, "invalid static shard membership"),
            (self.plan["summary"], "shards", 8.0, "invalid static shard summary"),
        ):
            with self.subTest(key=key), patch.dict(target, {key: wrong}):
                self.rebind_candidate_and_reject(error)

    def test_candidate_file_tampering(self):
        for path, raw, error in (
            (builder.SOURCE, b'{"synthetic":false}\n', "source size"),
            (builder.SOURCE, b'{"synthetic":null}\n', "source digest"),
            (builder.PLAN, encode(self.plan) + b" ", "plan bytes"),
            (builder.SELECTION, encode(self.selection) + b" ", "selection policy"),
            (builder.POLICY, (self.candidate / builder.POLICY).read_bytes() + b" ", "trusted candidate"),
        ):
            with self.subTest(path=path):
                before = (self.candidate / path).read_bytes()
                write(self.candidate, path, raw)
                try:
                    with self.assertRaisesRegex(ValueError, error):
                        self.build()
                finally:
                    write(self.candidate, path, before)
        self.plan["shards"][7]["membership_digest"] = "b" * 64
        self.write_manifest_plan()
        with self.assertRaisesRegex(ValueError, "invalid static shard membership"):
            self.build()


if __name__ == "__main__":
    unittest.main()
