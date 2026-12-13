"""Offline fixtures exercise Registry vision metric admission and accounting."""

from datetime import timedelta
import importlib.util
from io import BytesIO
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


spec = importlib.util.spec_from_file_location(
    "vision_metrics", Path(__file__).resolve().parents[1] / "scripts/report-registry-vision-metrics.py")
vision = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vision)


class RegistryVisionMetricsTest(unittest.TestCase):
    def setUp(self):
        self.observed = {"1": self.row("1"), "2": self.row("2"), "4": self.row("4")}
        baseline = [self.row(key) for key in ("1", "3", "4")]
        self.base = vision.row_hashes(vision.encode(baseline))
        self.candidate = vision.encode([{**baseline[0], "title": "changed"}, *baseline[1:]])
        self.head = vision.row_hashes(self.candidate)
        self.verified_at = "2026-12-13T03:00:00Z"
        self.producer_end = vision.timestamp("2026-12-13T01:00:00Z")
        self.as_of = vision.timestamp("2026-12-13T05:00:00Z")
        self.records = {}
        self.obs_id = "c" * 64
        self.policy = "catalogue-reconcile-v7"
        detail = {"identity": "1", "verified_at": self.verified_at, "detail": {"kind": "rest"},
                  "fingerprint": vision.sha(vision.encode([self.policy, self.obs_id, "changed", self.observed["1"]]))}
        self.set_detail(detail)
        self.evidence = {
            "key": {"canonical_sha256": "f" * 64, "policy": self.policy, "observation_id": self.obs_id},
            "status": "pending", "list_completeness": "unknown", "list_integrity": "count_matched",
            "candidate_sha256": vision.sha(self.candidate), "counts": {"changed": 2, "added": 1, "possibly_removed": 1},
            "dispositions": {"verified_update": 1, "needs_review": 2, "retry_pending": 1},
            "errors": 2, "errors_by_class": {"catalog_identity_missing": 1, "https://private.invalid/secret": 1},
            "pending": 1, "stable_not_revalidated": 0, "promotion_rows": 1,
            "promotion_counts": {"added": 0, "changed": 1, "verified": 1, "holds": 2, "pending": 1},
            "per_id": {
                "1": {"list_diff": "changed", "disposition": "verified_update", "detail_sha256": self.address,
                      "verified_at": self.verified_at, "detail_kind": "rest"},
                "2": {"list_diff": "added", "disposition": "needs_review", "error": True,
                      "reason": "https://private.invalid/secret"},
                "3": {"list_diff": "possibly_removed", "disposition": "needs_review", "error": True,
                      "reason": "catalog_identity_missing"},
                "4": {"list_diff": "changed", "disposition": "retry_pending", "reason": "request_budget"},
            },
        }
        self.diff = {"1": {"before": self.base["1"], "after": self.head["1"], "detail": self.address,
                          "verified_at": self.verified_at}}
        self.evidence["promotion_diff_bytes"] = len(vision.encode(self.diff))

    @staticmethod
    def row(key):
        return {"id": key, "source": {"system": "data.go.kr", "raw": {"api_type": "REST", "list_type": "PR0027"},
                                      "url": f"https://www.data.go.kr/catalog/{key}/openapi.json"}}

    def set_detail(self, detail):
        data = vision.encode(detail)
        self.address = vision.sha(data)
        self.records[self.address] = data

    def report(self):
        return vision.reconciliation(self.evidence, vision.encode(self.diff), self.candidate, self.records.__getitem__,
                                     self.observed, self.base, self.head, "f" * 64, self.producer_end, self.as_of)

    def finalize(self):
        row = self.evidence["per_id"]["4"]
        row.update(disposition="needs_review", error=True)
        self.evidence["errors"] += 1
        self.evidence["errors_by_class"]["request_budget"] = 1
        self.evidence["dispositions"] = {"verified_update": 1, "needs_review": 3}
        self.evidence["pending"] = self.evidence["promotion_counts"]["pending"] = 0
        self.evidence["promotion_counts"]["holds"] = 3

    def test_distinct_buckets_redaction_and_partial(self):
        unresolved, added, v2, v3 = self.report()
        self.assertEqual(unresolved, {"2", "3", "4"})
        self.assertEqual(added, 0)
        self.assertEqual(v2["reflected_count"], 1)
        self.assertIsNone(v2["verified_pending_count"])
        self.assertEqual(v3["listed"]["by_reason"], {"unknown_reason": {"count": 1, "ids": ["2"]}})
        self.assertEqual(v3["listed"]["retry_pending_ids"], ["4"])
        self.assertEqual(v3["omitted"]["by_reason"]["catalog_identity_missing"]["ids"], ["3"])
        self.assertNotIn(b"secret", vision.encode(v3))

    def test_head_hash_not_disposition_determines_age(self):
        self.finalize()
        self.assertIsNone(self.report()[2]["oldest_verified_pending_age_seconds"])
        self.head["1"] = self.base["1"]
        v2 = self.report()[2]
        self.assertEqual(v2["verified_pending_count"], 1)
        self.assertEqual(v2["oldest_verified_pending_age_seconds"], 7200)

    def test_recomputed_detail_digest_does_not_allow_fingerprint_or_time_tamper(self):
        original = vision.load(self.records[self.address])
        for field, value in (("fingerprint", "5" * 64), ("verified_at", "2026-12-14T03:00:00Z")):
            with self.subTest(field=field):
                detail = {**original, field: value}
                self.set_detail(detail)
                self.evidence["per_id"]["1"].update(detail_sha256=self.address, verified_at=detail["verified_at"])
                self.diff["1"].update(detail=self.address, verified_at=detail["verified_at"])
                with self.assertRaisesRegex(vision.InputError, "detail_identity_or_clock_mismatch"):
                    self.report()

    def test_unbound_after_and_wrong_before_fail(self):
        self.diff["1"]["before"] = "a" * 64
        with self.assertRaisesRegex(vision.InputError, "promotion_row_binding_mismatch"):
            self.report()
        self.diff["1"]["before"] = self.base["1"]
        self.diff["1"]["after"] = "not-a-hex-digest"
        self.evidence["promotion_diff_bytes"] = len(vision.encode(self.diff))
        with self.assertRaisesRegex(vision.InputError, "promotion_row_binding_mismatch"):
            self.report()

    def test_candidate_tamper_with_recomputed_input_pins(self):
        self.candidate += b" "
        with self.assertRaisesRegex(vision.InputError, "promotion_candidate_digest_mismatch"):
            self.report()
        candidate = vision.load(self.candidate)
        candidate[0]["title"] = "edited"
        self.candidate = vision.encode(candidate)
        self.evidence["candidate_sha256"] = vision.sha(self.candidate)
        with self.assertRaisesRegex(vision.InputError, "promotion_row_binding_mismatch"):
            self.report()
        self.diff["1"]["after"] = vision.row_hashes(self.candidate)["1"]
        candidate[1]["title"] = "unverified change"
        self.candidate = vision.encode(candidate)
        self.evidence["candidate_sha256"] = vision.sha(self.candidate)
        with self.assertRaisesRegex(vision.InputError, "promotion_candidate_row_set_mismatch"):
            self.report()

    def test_transport_attempt_is_counted_but_unsupported_preflight_is_not(self):
        self.evidence["per_id"]["2"].update(disposition="unsupported_coverage", error=False,
                                             reason="unsupported_detail_kind")
        self.evidence["per_id"]["4"].update(error=True, reason="detail_transport_failed")
        self.evidence["dispositions"] = {"verified_update": 1, "needs_review": 1, "retry_pending": 1,
                                         "unsupported_coverage": 1}
        self.evidence["errors_by_class"] = {"catalog_identity_missing": 1, "detail_transport_failed": 1}
        self.evidence["promotion_counts"]["holds"] = 1
        _, _, _, report = self.report()
        self.assertEqual(report["listed_evaluated_count"], 2)
        self.assertEqual(report["listed_not_attempted_count"], 1)
        self.assertEqual(report["listed"]["by_reason"], {"detail_transport_failed": {"count": 1, "ids": ["4"]}})
        self.assertEqual(report["listed"]["retry_pending_ids"], ["4"])

    def test_backdated_chain_does_not_appear_before_its_latest_ancestor(self):
        rows = ["tip 2026-12-12T15:44:09+00:00", "middle 2026-12-12T15:00:00+00:00",
                "parent 2026-12-13T09:20:17+09:00", "root 2026-12-12T00:00:00+00:00"]
        clocks = vision.ancestry_clocks(rows)
        self.assertEqual(clocks["tip"], vision.timestamp("2026-12-13T00:20:17Z"))
        self.assertEqual(clocks["tip"], clocks["middle"])
        self.assertGreater(clocks["tip"], vision.timestamp("2026-12-12T23:59:59Z"))

    def test_genuine_zip_sidecars_are_optional_but_bounded_and_regular(self):
        inputs = {"candidate.registry.json": self.candidate, "evidence.json": b"{}", "promotion-diff.json": b"{}"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "shadow.zip"
            def bundle(extra):
                with ZipFile(path, "w") as archive:
                    for name, value in [*inputs.items(), *extra]:
                        archive.writestr(name, value)
                return vision.shadow_files(path, vision.sha(b"{}"), vision.sha(b"{}"), vision.sha(path.read_bytes()))
            with bundle([(name, b"report") for name in sorted(vision.RELEASE_SIDECARS)]) as result:
                self.assertEqual(result[2], self.candidate)
            with self.assertRaisesRegex(vision.InputError, "shadow_sidecar_size_invalid"):
                with bundle([("release-diff-stat.txt", b"x" * ((1 << 20) + 1))]):
                    pass
            symlink = ZipInfo("release-sha256.txt")
            symlink.create_system = 3
            symlink.external_attr = stat.S_IFLNK << 16
            for name in ("../release-sha256.txt", "release-diff-unexpected.txt", symlink):
                with self.subTest(name=name), self.assertRaisesRegex(vision.InputError, "archive_members_invalid"):
                    with bundle([(name, b"report")]):
                        pass

    def test_dry_promotion_checkout_is_bounded_and_never_read(self):
        sources = {"candidate.registry.json": self.candidate, "evidence.json": b"{}", "promotion-diff.json": b"{}"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dry-promotion.zip"

            def bundle(extra):
                with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
                    for name, value in [*sources.items(), *extra]:
                        archive.writestr(name, value)
                return vision.shadow_files(path, vision.sha(b"{}"), vision.sha(b"{}"), vision.sha(path.read_bytes()))

            checkout = [("datapan-cli/", b""), ("datapan-cli/go.mod", b"module fixture"),
                        ("datapan-cli/.git/config", b"ignored")]
            checkout.extend((f"datapan-cli/internal/pkg/{n}.go", b"ignored") for n in range(304))
            original = ZipFile.open

            def open_named(archive, name, *args, **kwargs):
                self.assertNotIn("datapan-cli/", name if isinstance(name, str) else name.filename)
                return original(archive, name, *args, **kwargs)

            accepted = bundle(checkout)
            with patch.object(ZipFile, "open", open_named), accepted as result:
                self.assertEqual(result[2], self.candidate)

            symlink = ZipInfo("datapan-cli/linked")
            symlink.create_system = 3
            symlink.external_attr = stat.S_IFLNK << 16
            invalid = (
                ([("datapan-cli/../escape", b"x")], "shadow_cli_subtree_entry_invalid"),
                ([("datapan-cli/a//b", b"x")], "shadow_cli_subtree_entry_invalid"),
                ([("datapan-cli/a\\b", b"x")], "shadow_cli_subtree_entry_invalid"),
                ([(symlink, b"go.mod")], "archive_members_invalid"),
                ([("datapan-cli/one", b"x"), ("datapan-cli/one/child", b"x")], "shadow_cli_subtree_path_conflict"),
                ([("datapan-cli/large", b"x" * ((8 << 20) + 1))], "shadow_cli_subtree_entry_invalid"),
                ([(f"datapan-cli/large{n}", b"x" * (7 << 20)) for n in range(5)], "shadow_cli_subtree_limit_exceeded"),
                ([(f"datapan-cli/entry{n}", b"") for n in range(4097)], "shadow_cli_subtree_limit_exceeded"),
            )
            for members, error in invalid:
                with self.subTest(error=error), self.assertRaisesRegex(vision.InputError, error):
                    with bundle(members):
                        pass
            with self.assertWarns(UserWarning):
                duplicate = bundle([("datapan-cli/go.mod", b"x"), ("datapan-cli/go.mod", b"y")])
            with self.assertRaisesRegex(vision.InputError, "archive_members_invalid"):
                with duplicate:
                    pass

    def test_fails_closed_on_omitted_id_and_incomplete_report(self):
        item = self.evidence["per_id"].pop("3")
        with self.assertRaisesRegex(vision.InputError, "reconciliation_accounting_mismatch"):
            self.report()
        self.evidence["per_id"]["3"] = item
        self.evidence["status"] = "failed"
        with self.assertRaisesRegex(vision.InputError, "reconciliation_incomplete"):
            self.report()

    def test_pins_and_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "artifact"
            path.write_bytes(b"tampered")
            with self.assertRaisesRegex(vision.InputError, "input_digest_mismatch"):
                vision.pinned(path, vision.sha(b"approved"))
        with self.assertRaisesRegex(vision.InputError, "duplicate_json_key"):
            vision.load(b'{"1":1,"1":2}')

    def collector_fixture(self, *, limit=0, observed_at="2026-12-13T00:30:00Z"):
        candidate = vision.encode(list(self.observed.values()))
        diff = vision.encode({"provider": "data.go.kr", "limit": limit, "truncated": False,
                              "counts": {"new": 3}, "new": "list"})
        fields = {"source_id": "data_go_kr", "observed_at": observed_at}
        work = {**fields, "schema_version": "datapan.upstream-refresh-work-packet.v1", "snapshot": "list", "diff": "diff"}
        refresh = {**fields, "schema_version": "datapan.upstream-refresh-evidence.v1", "baseline": {},
                   "snapshot": {"path": "list", "records": 3, "bytes": len(candidate), "sha256": vision.sha(candidate)},
                   "collection": {"succeeded": True}, "diff": {"path": "diff", "sha256": vision.sha(diff)}}
        refresh_bytes = vision.encode(refresh)
        buf = BytesIO()
        with ZipFile(buf, "w") as archive:
            archive.writestr("candidate.registry.json", candidate)
            archive.writestr("catalog-diff.json", diff)
            archive.writestr("upstream-refresh-work-packet.json", vision.encode(work))
            archive.writestr("upstream-refresh-evidence.json", refresh_bytes)
        data, sha = buf.getvalue(), vision.sha(refresh_bytes)
        observation = vision.sha(f'["123",1,"{sha}"]'.encode())
        proof = {"schema_version": "datapan.upstream-catalogue-admission-envelope.v1", "run_attempt": 1,
                 "observed_at": observed_at, "repository": "StatPan/datapan-registry", "producer_run_id": "123",
                 "event": "schedule", "artifact_name": "upstream-catalog-refresh-123", "observation_id": observation,
                 "archive_sha256": vision.sha(data), "artifact_digest_sha256": vision.sha(data),
                 "archive_size_bytes": len(data), "artifact_size_bytes": len(data),
                 "run_started_at": "2026-12-13T00:00:00Z", "observe_job_started_at": "2026-12-13T00:01:00Z",
                 "artifact_created_at": "2026-12-13T00:35:00Z", "observe_job_completed_at": "2026-12-13T00:36:00Z",
                 "run_completed_at": "2026-12-13T00:37:00Z", "artifact_expires_at": "2027-01-13T00:00:00Z",
                 "refresh_evidence_sha256": sha, "list_sha256": vision.sha(candidate)}
        return data, {"observation": proof, "key": {"observation_id": observation}}

    def test_producer_rejects_sample_and_future_observation_with_valid_digests(self):
        data, evidence = self.collector_fixture()
        self.assertEqual(vision.collector(data, evidence, "123", self.as_of)[0], self.observed)
        data, evidence = self.collector_fixture(limit=3)
        with self.assertRaisesRegex(vision.InputError, "producer_partial_or_sampled"):
            vision.collector(data, evidence, "123", self.as_of)
        data, evidence = self.collector_fixture(observed_at="2026-12-13T00:40:00Z")
        with self.assertRaisesRegex(vision.InputError, "producer_clock_mismatch"):
            vision.collector(data, evidence, "123", self.as_of)

    def test_projection_deduplicates_and_ignores_expired_or_unregistered(self):
        snapshot = "2026-12-13T04:00:00Z"
        inputs = {"registry": vision.REGISTRY, "registry_source_sha256": "r", "operation_manifest": vision.OPERATIONS,
                  "operation_manifest_sha256": "m", "latest_verification": vision.LATEST, "latest_verification_sha256": "l"}
        ops = [{"identity_key": str(n), "source_id": vision.SOURCE, "dataset_id": key,
                "contract_sha256": f"contract{n}", "contract_complete": True, "operation_manifest_id": f"op{n}"}
               for n, key in enumerate(["1", "1", "2", "3"])]
        evidence = [{"identity_key": op["identity_key"], "status": "verified", "disposition": "eligible",
                     "verified_at": when, "dataset_id": op["dataset_id"], "contract_sha256": op["contract_sha256"]}
                    for op, when in zip(ops, [snapshot, snapshot, "2026-11-13T04:01:00Z", snapshot])]
        projection = {"inputs": inputs, "generated_at": snapshot, "freshness": {"as_of": snapshot, "fresh_days": 30},
                      "operations": ops, "current_evidence": evidence}
        def evaluate():
            return vision.eligible_ids(projection, {"op0": "1", "op1": "1", "op2": "2"}, as_of=self.as_of,
                                       registry_sha="r", manifest_sha="m", latest_sha="l")[2]
        self.assertEqual(evaluate(), {"1": vision.timestamp(snapshot)})
        evidence[0]["contract_sha256"] = "not_bound"
        with self.assertRaisesRegex(vision.InputError, "eligible_evidence_mismatch"):
            evaluate()

    def test_daily_gross_does_not_collapse_to_net(self):
        expired = self.as_of - timedelta(days=31)
        early = self.as_of - timedelta(days=2)
        result = vision.evidence_transitions({}, [(self.as_of - timedelta(days=2), {"1": expired, "2": early}),
                                                   (self.as_of, {"2": early, "3": early})], 30, ["rev"])
        self.assertEqual(result["gross_new_verified_ids_per_day"], 3)
        self.assertEqual(result["aged_out_verified_ids_per_day"], 1)
        self.assertEqual(result["other_verified_ids_lost_per_day"], 0)
        self.assertIsNone(vision.movements(None)["gross_new_verified_ids_per_day"])


if __name__ == "__main__":
    unittest.main()
