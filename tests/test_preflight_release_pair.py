"""Synthetic pairs exercise production formats, never attest real producer runs."""

import copy
import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_build_health_live_admission as health_fixture
from test_build_health_live_admission import ADMITTED, CANDIDATE, PRODUCER, RUN_ID, encode, sha, write

import preflight_release_pair as pair


class ReleasePairPreflightTest(unittest.TestCase):
    def setUp(self):
        # Reuse the producer-shaped Health export (all eight original shards).
        fixture = health_fixture.HealthLiveBuilderTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.fixture = fixture
        self.root = fixture.candidate.parent
        self.data = self.root / "data"
        self.data_pin = self.root / "trusted-data.json"
        self.health_pin = self.root / "trusted-health.json"
        self.clock = ADMITTED
        self.registry = {
            "manifest_path": pair.health.MANIFEST, "policy_path": pair.health.POLICY,
            "source_path": pair.health.SOURCE,
            **{k: v for k, v in fixture.aggregate["registry"].items() if k != "source_revision"},
        }
        # Synthetic candidate bytes exercise the full gate via the same anchor
        # check. Only the pin constants differ from the production invocation.
        self.candidate_hashes = {
            path: sha((fixture.candidate / path).read_bytes()) for path in pair.CANDIDATE_SHA256
        }
        self.enterContext(patch.object(pair, "CANDIDATE_SHA256", self.candidate_hashes))
        self.enterContext(patch.object(pair, "CANDIDATE_REVISION", CANDIDATE))
        self.data_identity = self.identity(pair.DATA_REPOSITORY, pair.DATA_WORKFLOW, "b" * 40, "4321001",
                                           "data-go-kr-redacted-full-observation-4321001")
        self.provenance = {
            "schema_version": "datapan.catalog-workflow-provenance.v1",
            **{key: self.data_identity[key] for key in ("repository", "workflow", "ref", "revision")},
            "run_id": int(self.data_identity["run_id"]), "run_attempt": self.data_identity["attempt"],
            "artifact_name": self.data_identity["artifact"],
        }
        self.health_identity = self.identity(pair.health.REPOSITORY, pair.HEALTH_WORKFLOW, PRODUCER,
                                             "8675309", f"health-registry-observation-{PRODUCER}-8675309-1")
        candidate = {"schema_version": "datapan.data-go-kr-redacted-catalog-candidate.v1",
                     "records": [{"key": "0" * 64, "catalog_fingerprint": "1" * 64}]}
        candidate_sha = sha(write(self.data, pair.DATA_CANDIDATE, self.canonical(candidate)))
        inputs = {f"{when}_normalized_candidate_sha256": candidate_sha for when in ("previous", "current")}
        diff = {"schema_version": "datapan.catalog-full-diff.v1", **inputs, "changes": []}
        diff_sha = sha(write(self.data, pair.DATA_DIFF, self.canonical(diff)))
        self.receipt = {
            "schema_version": "datapan.catalog-observation-receipt.v1",
            "provenance": {"kind": "observed_provider", "observed_provider_evidence": True},
            "collector": {"revision": self.data_identity["revision"]},
            "observation_time": "2026-12-13T11:55:00Z",
            "registry_baseline": {"reference": "manifest.json", "binding_kind": "registry_candidate_manifest",
                                  "sha256": self.registry["manifest_sha256"]},
            "outcome": "no_change", "collection": {"state": "complete"},
            "counts": {"previous_records": 1, "current_records": 1, "changes": 0},
            "redaction": dict.fromkeys(("credential_values_present", "credential_bearing_urls_present",
                                        "raw_response_bodies_present"), False),
            "catalog_inputs": inputs, "candidate": {"sha256": candidate_sha, "record_count": 1},
            "full_diff": {"sha256": diff_sha, "change_count": 0,
                          "summary": {"counts": dict.fromkeys(("new", "changed", "deleted", "unchanged"), 0),
                                      "changes": []}},
        }
        self.catalog = {
            "schema_version": pair.admission.SCHEMA_VERSION, "receipt_kind": pair.admission.CATALOG_KIND,
            "producer": {"repository": pair.DATA_REPOSITORY, "revision": self.data_identity["revision"],
                         "receipt_path": pair.DATA_RECEIPT},
            "registry": self.registry, "scope": {"provider": "data_go_kr", "subject": "upstream_catalog"},
            "outcome": "no_change",
            "redaction": {"secret_values_present": False, "secret_hashes_present": False,
                          "request_urls_present": False, "response_bodies_present": False,
                          "forbidden_fields_checked": ["credential_value", "credential_hash", "authorization_header",
                                                       "service_key", "api_key"]},
        }
        self.bind_data()
        self.bind_health()
        self.args = dict(candidate_root=fixture.candidate, data_root=self.data, health_root=fixture.health,
                         data_pin=self.data_pin, health_pin=self.health_pin, admission_time=self.clock)

    @staticmethod
    def canonical(value):
        return pair.admission.canonical_json(value)

    @staticmethod
    def identity(repository, workflow, revision, run_id, artifact):
        return dict(repository=repository, workflow=workflow, ref="refs/heads/main", event="workflow_dispatch",
                    conclusion="success", revision=revision, run_id=run_id, attempt=1, artifact=artifact)

    def bind_data(self, *, receipt_path=pair.DATA_RECEIPT, generated_at=None):
        self.receipt["receipt_sha256"] = pair.admission.canonical_digest(self.receipt, "receipt_sha256")
        body = write(self.data, pair.DATA_RECEIPT, self.canonical(self.receipt))
        self.catalog["producer"].update(receipt_sha256=sha(body), receipt_path=receipt_path)
        self.catalog["generated_at"] = generated_at or (
            pair.admission.parse_time(self.receipt["observation_time"], "test").isoformat(timespec="seconds")
            .removesuffix("+00:00") + "Z"
        )
        self.catalog["receipt_digest"] = pair.admission.canonical_digest(self.catalog)
        write(self.data, pair.DATA_ENVELOPE, self.canonical(self.catalog))
        write(self.data, pair.DATA_PROVENANCE, self.canonical(self.provenance))
        self.data_identity["sha256"] = {path: sha((self.data / path).read_bytes()) for path in pair.DATA_PATHS}
        self.data_pin.write_bytes(encode(self.data_identity))

    def bind_health(self, raw=None):
        self.health_identity["sha256"] = {f"runs/{RUN_ID}.json": self.fixture.write_aggregate(raw)}
        self.health_pin.write_bytes(encode(self.health_identity))

    def preflight(self, **overrides):
        return pair.preflight(**(self.args | overrides))

    def cli(self, **overrides):
        args = ["preflight_release_pair.py"]
        for key, value in (self.args | overrides).items():
            args.extend(("--" + key.replace("_", "-"), str(value)))
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(out), redirect_stderr(err):
            status = pair.main()
        return status, out.getvalue(), err.getvalue()

    def snapshot(self):
        return {path.relative_to(self.root): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
                for path in self.root.rglob("*")}

    def test_pair_calls_native_strict_validation_and_is_read_only(self):
        last_good = self.root / "last-good-pointer.json"
        last_good.write_bytes(b"sentinel")
        before = self.snapshot()
        with patch.object(pair.admission, "validate_required_pre_publication",
                          wraps=pair.admission.validate_required_pre_publication) as validate:
            status, out, err = self.cli()
        self.assertEqual((status, err), (0, ""))
        self.assertIn("not publication authorization or live execution", out)
        validate.assert_called_once()
        self.assertEqual(validate.call_args.kwargs["manifest_path"], Path("manifest.json"))
        self.assertEqual(validate.call_args.args[0][0], self.catalog)
        self.assertEqual(validate.call_args.args[0][1]["producer"]["receipt_path"], f"runs/{RUN_ID}.json")
        self.assertEqual(self.snapshot(), before)
        status, out, err = self.cli(admission_time="2026-12-13T12:10:01Z")
        self.assertEqual((status, out), (1, ""))
        self.assertIn("Health producer", err)
        self.assertEqual(self.snapshot(), before)

    def test_pin_identity_must_match_dedicated_successful_original_runs(self):
        cases = (
            (self.data_pin, self.data_identity, {"revision": "c" * 40}, "workflow provenance"),
            (self.data_pin, self.data_identity, {"repository": pair.health.REPOSITORY}, "first-attempt"),
            (self.data_pin, self.data_identity, {"attempt": True}, "first-attempt"),
            (self.data_pin, self.data_identity, {"conclusion": "failure"}, "first-attempt"),
            (self.data_pin, self.data_identity, {"run_id": "8675309"}, "distinct workflow runs"),
            (self.data_pin, self.data_identity, {"run_id": "7654321"}, "wrong artifact name"),
            (self.health_pin, self.health_identity, {"workflow": pair.DATA_WORKFLOW}, "first-attempt"),
            (self.health_pin, self.health_identity, {"artifact": "rehearsal"}, "wrong artifact name"),
            (self.health_pin, self.health_identity, {"revision": "c" * 40,
             "artifact": f"health-registry-observation-{'c' * 40}-8675309-1"}, "Health producer"),
        )
        for path, original, overrides, reason in cases:
            with self.subTest(overrides=overrides):
                path.write_bytes(encode(original | overrides))
                with self.assertRaisesRegex(pair.PreflightError, reason):
                    self.preflight()
                path.write_bytes(encode(original))

    def test_data_same_commit_cannot_cross_runs_or_omit_workflow_provenance(self):
        run_b = {"run_id": "7654321", "artifact": "data-go-kr-redacted-full-observation-7654321"}
        self.data_pin.write_bytes(encode(self.data_identity | run_b))
        # All five hashes (and the commit) still match run A; the identity does not.
        with self.assertRaisesRegex(pair.PreflightError, "workflow provenance"):
            self.preflight()
        self.data_pin.write_bytes(encode(self.data_identity))
        (self.data / pair.DATA_PROVENANCE).unlink()
        with self.assertRaisesRegex(pair.PreflightError, "Data evidence is unreadable"):
            self.preflight()

    def test_data_provenance_rejects_rehashed_identity_drift_and_noninteger_attempt(self):
        original = self.provenance.copy()
        for key, value in (("workflow", pair.HEALTH_WORKFLOW), ("revision", "c" * 40), ("ref", "refs/heads/other"),
                           ("repository", pair.health.REPOSITORY), ("run_attempt", True), ("run_id", "4321001"),
                           ("artifact_name", "wrong-artifact")):
            with self.subTest(key=key):
                self.provenance = original | {key: value}
                self.bind_data()
                with self.assertRaisesRegex(pair.PreflightError, "workflow provenance"):
                    self.preflight()

    def test_substitutions_in_each_original_producer_artifact_fail(self):
        paths = [self.data / p for p in sorted(pair.DATA_PATHS)] + [self.fixture.aggregate_path]
        paths += [self.fixture.health / f"shards/{index}/receipt.json" for index in range(8)]
        for path in paths:
            with self.subTest(path=path):
                original = path.read_bytes()
                path.write_bytes(original + b" ")
                with self.assertRaises(pair.PreflightError):
                    self.preflight()
                path.write_bytes(original)
        # Even a byte-identical alias is not the original producer path.
        diff = self.data / pair.DATA_DIFF
        alias = self.data / "alias.json"
        diff.rename(alias)
        diff.symlink_to(alias.name)
        with self.assertRaisesRegex(pair.PreflightError, "aliased"):
            self.preflight()

    def test_candidate_identity_and_native_manifest_artifact_validation(self):
        selection = self.fixture.candidate / pair.health.SELECTION
        original = selection.read_bytes()
        selection.write_bytes(original + b" ")
        with self.assertRaisesRegex(pair.PreflightError, "fixed revision"):
            self.preflight()
        selection.write_bytes(original)
        # A non-Health manifest artifact reaches the full native manifest check.
        self.fixture.manifest["artifacts"].append({"path": "static.json", "bytes": 2, "sha256": sha(b"{}")})
        self.fixture.manifest["artifact_count"] += 1
        binding = pair.admission.health_plan_manifest_binding(self.fixture.manifest)
        self.fixture.plan["manifest_binding"]["sha256"] = binding
        manifest_sha = self.fixture.write_manifest_plan()
        self.candidate_hashes[pair.health.MANIFEST] = manifest_sha
        self.registry["manifest_sha256"] = manifest_sha
        self.receipt["registry_baseline"]["sha256"] = manifest_sha
        self.fixture.aggregate["registry"]["manifest_sha256"] = manifest_sha
        for shard in self.fixture.aggregate["shards"]:
            shard["manifest_sha256"] = manifest_sha
        write(self.fixture.candidate, "static.json", b"{}")
        self.bind_data()
        self.bind_health()
        self.preflight()
        write(self.fixture.candidate, "static.json", b"[]")
        with self.assertRaisesRegex(pair.PreflightError, "native strict"):
            self.preflight()

    def test_single_caller_clock_preserves_data_and_health_edges(self):
        # 599s and the inclusive 600s Health edge are accepted.
        self.preflight(admission_time="2026-12-13T12:09:59.123456789Z")
        self.preflight()
        for clock in ("2026-12-13T12:10:00.123456790Z", "2026-12-13T12:10:01.123456789Z",
                      "2026-12-13T12:00:08.123456788Z"):
            with self.subTest(clock=clock), self.assertRaisesRegex(pair.PreflightError, "Health producer"):
                self.preflight(admission_time=clock)
        self.receipt["observation_time"] = "2026-12-12T12:10:00Z"
        self.bind_data()
        self.preflight(admission_time="2026-12-13T12:10:00Z")  # exactly 24h
        for time in ("2026-12-12T12:10:00.123456788Z", "2026-12-13T12:10:00.123456790Z"):
            self.receipt["observation_time"] = time
            self.bind_data()
            with self.assertRaisesRegex(pair.PreflightError, "Data observation is stale or in the future"):
                self.preflight()
        for clock in ("2026-12-13T12:10:00", "2026-12-13 12:10:00Z", "2026-12-13T12:10:00+01:60"):
            with self.subTest(clock=clock), self.assertRaisesRegex(pair.PreflightError, "explicit RFC3339"):
                self.preflight(admission_time=clock)

    def test_data_envelope_clock_must_match_original_observation_as_canonical_utc_second(self):
        clock = "2026-12-13T12:10:00Z"
        self.receipt["observation_time"] = clock
        self.bind_data()
        self.preflight(admission_time=clock)
        for timestamp in ("2026-12-13T12:10:00.000000999Z", "2026-12-13 12:10:00Z",
                          "2026-12-13T12:10:00.000000Z", "2026-12-13T12:10:00+00:00",
                          "2026-12-13T12:09:59Z"):
            with self.subTest(timestamp=timestamp):
                self.bind_data(generated_at=timestamp)
                with self.assertRaisesRegex(pair.PreflightError, "canonical UTC observation second"):
                    self.preflight(admission_time=clock)

    def test_rehashed_candidates_cannot_bypass_native_rules_or_original_paths(self):
        self.bind_data(receipt_path="receipts/./catalog-observation.json")
        with self.assertRaisesRegex(pair.PreflightError, "original receipt path"):
            self.preflight()
        self.receipt["provenance"] = {"kind": "fixture", "observed_provider_evidence": False}
        self.bind_data()
        with self.assertRaisesRegex(pair.PreflightError, "native strict"):
            self.preflight()

    def test_malformed_files_fail_without_echo_or_output(self):
        for raw in (b'{"private":"DO_NOT_ECHO","private":1}', b'{"a":1e999}', b'[]', b'\xff', b'x' * 8193):
            self.data_pin.write_bytes(raw)
            status, out, err = self.cli()
            self.assertEqual((status, out), (1, ""))
            self.assertIn("Data pin", err)
            self.assertNotIn("DO_NOT_ECHO", err)
        self.bind_data()
        self.bind_health(b'{"private":"DO_NOT_ECHO","private":1}')
        status, out, err = self.cli()
        self.assertEqual((status, out), (1, ""))
        self.assertIn("Health producer", err)
        self.assertNotIn("DO_NOT_ECHO", err)

    def test_embedded_or_aliased_pins_and_overlapping_roots_fail(self):
        embedded = self.data / "trusted-data.json"
        embedded.write_bytes(self.data_pin.read_bytes())
        alias = self.root / "alias-pin.json"
        alias.symlink_to(self.data_pin.name)
        for pin in (embedded, alias):
            with self.subTest(pin=pin), self.assertRaisesRegex(pair.PreflightError, "independent file"):
                self.preflight(data_pin=pin)
        with self.assertRaisesRegex(pair.PreflightError, "distinct and disjoint"):
            self.preflight(health_root=self.data)

    def test_health_aggregate_cannot_name_another_candidate_or_run_even_if_rehashed(self):
        original = copy.deepcopy(self.fixture.aggregate)
        for section, key, value in (("registry", "source_revision", "f" * 40), ("run", "run_id", "health-run-gha-8675310-1")):
            with self.subTest(key=key):
                self.fixture.aggregate = copy.deepcopy(original)
                self.fixture.aggregate[section][key] = value
                self.bind_health()
                with self.assertRaisesRegex(pair.PreflightError, "Health producer"):
                    self.preflight()
