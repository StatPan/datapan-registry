"""Exercise the verification-only historical reproof boundary offline."""

from copy import deepcopy
from io import BytesIO
from pathlib import Path
import runpy
import unittest
from zipfile import ZipFile


M = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/runtime_freshness_plan_reproof.py"))


def zip_packet(report, receipt):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("verification.json", report)
        archive.writestr("run-receipt.json", receipt)
    payload = buffer.getvalue()
    return f"123\tsha256:{M['sha'](payload)}\n".encode(), payload


class HistoricalReproofTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pin = {"id": M["FIRST"], "run_number": 147, "head_sha": "a" * 40, "run_attempt": 1, "event": "schedule"}
        run_id = str(cls.pin["id"])
        cls.report = {"generated_at": "2026-11-21T02:00:00Z", "provider": "data.go.kr", "limit": 800,
                      "truncated": False, "filtered_count": 800, "summary": {"total": 800, "verified": 0,
                      "failed": 0, "skipped": 800, "unknown": 0}, "results": []}
        cls.plans = []
        for index in range(8):
            plan = {"operations": []}
            for number in range(index * 100 + 1, (index + 1) * 100 + 1):
                dataset = str(number)
                identity = f"data_go_kr:{dataset}:1"
                binding = {"schema_version": "datapan.runtime-freshness-plan-contract-binding.v1", "identity_key": identity,
                           "source_id": "data_go_kr", "dataset_id": dataset, "upstream_api_id": dataset, "operation_key": "1"}
                binding.update({key: "b" * 64 for key in ("source_identity_sha256", "method_action_sha256",
                               "parameter_contract_sha256", "contract_sha256", "source_snapshot_sha256", "operation_manifest_sha256")})
                plan["operations"].append({"identity_key": identity, "dataset_id": dataset, "operation": "fetch", "contract_binding": binding})
            cls.plans.append(plan)
            digest = M["sha"](M["encode"](plan))
            for operation in plan["operations"]:
                cls.report["results"].append({**operation, "title": "Public dataset", "provider": "data.go.kr",
                    "dependency_class": "data_go_kr_gateway", "status": "skipped", "duration_ms": 0,
                    "contract_binding": M["bind_result_to_plan"](operation["contract_binding"], run_id=run_id, plan_sha256=digest)})
        cls.report_bytes = M["encode"](cls.report)
        ids = {"count": 800, "sha256": M["digest_list"](sorted(row["identity_key"] for row in cls.report["results"]))}
        last = M["file_ref"](M["shard_path"](run_id, 7, "batch-plan.json"), M["encode"](cls.plans[-1]))
        cls.receipt = {
            "schema_version": "datapan.runtime-freshness-run-receipt.v1", "generated_at": "2026-11-21T02:00:00Z", "run_id": run_id,
            "summary": {"expected_shards": 8, "shards": 8, "planned_operations": 800, "reported_results": 800,
                        "verified": 0, "failed": 0, "skipped": 800, "unknown": 0},
            "identity_equality": {"identity_algorithm": "data_go_kr.batch-plan-identity-key.v1",
                                  "result_identity_field": "identity_key", "result_mapping_fields": ["dataset_id", "operation"],
                                  "digest_algorithm": "sha256-canonical-json-array.v1", "planned": ids, "reported": ids, "equal": True},
            "combined_verification": M["file_ref"]("consolidated/verification.json", cls.report_bytes),
            "shards": [{"shard_index": index, "operation_count": 100, "exit_code": 0, "batch_plan": last,
                        "verification": M["file_ref"](M["shard_path"](run_id, index, "verification.json"), b"shard")}
                       for index in range(8)],
            "redaction": dict.fromkeys(("secret_values_present", "secret_hashes_present", "request_urls_present", "response_bodies_present"), False),
        }
        cls.meta, cls.zip = zip_packet(cls.report_bytes, M["encode"](cls.receipt))
        cls.identity, cls.artifact, _, _, cls.groups = M["evidence"](cls.pin, cls.meta, cls.zip)
        source = {"code": {path: sorted(allowed)[0] for path, allowed in M["CODE_OBJECTS"].items()},
                  "inputs": {path: {"git_blob": "c" * 40, "bytes": 100, "sha256": "b" * 64}
                             for path in (M["QUEUE"], M["REGISTRY"], M["MANIFEST"], "manifest.json")}}
        refs = M["prove_plans"](run_id, cls.plans, cls.groups)
        cls.record, cls.derived = M["make_record"](cls.identity, cls.artifact, cls.receipt, source, refs, cls.groups)
        cls.raw = M["encode"](cls.record, sort_keys=True)

    def validate(self, record=None, digest=None, pin=None, meta=None, zip_bytes=None):
        return M["validate_reproof"](self.raw if record is None else record, trusted_record_sha256=digest or M["sha"](self.raw),
            trusted_pin=self.pin if pin is None else pin, artifact_metadata=self.meta if meta is None else meta,
            artifact_zip=self.zip if zip_bytes is None else zip_bytes)

    def test_verbatim_report_and_derived_exclusively_replaces_batch_plan_refs(self):
        report, derived = self.validate()
        self.assertEqual(report, self.report_bytes)
        self.assertEqual(derived, self.derived)
        observed = M["load"](derived)
        self.assertEqual(len({shard["batch_plan"]["sha256"] for shard in observed["shards"]}), 8)
        for actual, raw in zip(observed["shards"], self.receipt["shards"], strict=True):
            actual["batch_plan"] = raw["batch_plan"]
        self.assertEqual(observed, self.receipt)

    def test_zip_bytes_artifact_identity_and_pinned_attempt_tamper(self):
        with self.assertRaisesRegex(ValueError, "ZIP digest"):
            self.validate(zip_bytes=self.zip + b"modified")
        with self.assertRaisesRegex(ValueError, "does not reconcile"):
            self.validate(meta=self.meta.replace(b"123", b"124", 1))
        with self.assertRaisesRegex(ValueError, "eligible trusted producer pin"):
            self.validate(pin={**self.pin, "run_attempt": 2})
        with self.assertRaisesRegex(ValueError, "does not reconcile"):
            self.validate(pin={**self.pin, "head_sha": "d" * 40})

    def test_unproven_run_and_untrusted_record_digest(self):
        with self.assertRaisesRegex(ValueError, "eligible trusted producer pin"):
            self.validate(pin={**self.pin, "id": M["FIRST"] - 1})
        with self.assertRaisesRegex(ValueError, "unproven or tampered"):
            self.validate(record=self.raw + b"\n")
        with self.assertRaisesRegex(ValueError, "unproven or tampered"):
            self.validate(digest="g" * 64)

    def test_bad_membership_and_full_binding_even_with_same_digest_group(self):
        groups = deepcopy(self.groups)
        digest = M["sha"](M["encode"](self.plans[0]))
        group = groups[digest]
        identity = next(iter(group))
        group[identity]["contract_binding"]["contract_sha256"] = "e" * 64
        with self.assertRaisesRegex(ValueError, "exact operation binding"):
            M["prove_plans"](self.identity["run_id"], self.plans, groups)
        group["data_go_kr:tampered:1"] = group.pop(identity)
        with self.assertRaisesRegex(ValueError, "exact operation membership"):
            M["prove_plans"](self.identity["run_id"], self.plans, groups)

    def test_stale_derived_hash_and_final_shard_even_if_record_repinned(self):
        record = deepcopy(self.record)
        record["derived_receipt"]["sha256"] = "f" * 64
        raw = M["encode"](record, sort_keys=True)
        with self.assertRaisesRegex(ValueError, "does not reconcile"):
            self.validate(record=raw, digest=M["sha"](raw))
        record = deepcopy(self.record)
        record["shards"][-1]["batch_plan"]["bytes"] += 1
        raw = M["encode"](record, sort_keys=True)
        with self.assertRaisesRegex(ValueError, "regenerated final shard disagrees"):
            self.validate(record=raw, digest=M["sha"](raw))

    def test_reject_invalid_diagnostic_before_proof(self):
        report = deepcopy(self.report)
        report["results"][0]["duration_ms"] = -1
        meta, payload = zip_packet(M["encode"](report), M["encode"](self.receipt))
        with self.assertRaisesRegex(ValueError, "schema mismatch"):
            self.validate(meta=meta, zip_bytes=payload)


if __name__ == "__main__":
    unittest.main()
