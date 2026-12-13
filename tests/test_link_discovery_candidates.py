import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlsplit
from zipfile import ZipFile


SPEC = importlib.util.spec_from_file_location(
    "link_discovery", Path(__file__).resolve().parents[1] / "scripts/validate-link-discovery-candidates.py"
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def write_json(path, value):
    data = json.dumps(value, ensure_ascii=False).encode()
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def subject(identity, organization="Test organization", endpoint=None, organization_code="1234567"):
    return {
        "id": identity,
        "provider": "data.go.kr",
        "organization": organization,
        "operations": [{"endpoint": endpoint}] if endpoint else [],
        "source": {
            "system": "data.go.kr", "url": MODULE.CATALOGUE.format(identity),
            "raw": {"api_type": "LINK", "list_id": identity, "org_nm": organization, "org_cd": organization_code,
                    "is_deleted": "N", "is_list_deleted": "N"},
        },
    }


class LinkDiscoveryCandidatesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "details").mkdir()
        self.source_path = self.root / "source.json"
        self.collector_archive = self.root / "collector.zip"
        self.contract = json.loads(MODULE.CONTRACT.read_bytes())
        self.producer = self.contract["producer"]
        obs = self.producer["observation"]
        self.evidence = {
            "observation": {**obs, "artifact_digest_sha256": obs["archive_sha256"]},
            "key": {"canonical_sha256": self.producer["source_baseline_sha256"],
                    "observation_id": obs["observation_id"]},
            "per_id": {},
        }
        self.rows = self.contract["candidates"]
        self.hosts = {urlsplit(row["discovery_url"]).hostname for row in self.rows}
        self.shadow_rows = []
        self.collector_rows = []
        for i, row in enumerate(self.rows):
            args = row["dataset_id"], row["organization"]
            kwargs = {"organization_code": row["organization_code"]}
            self.collector_rows.append(subject(*args, **kwargs))
            if i < 11:
                self.shadow_rows.append(subject(*args, **kwargs))
            self.bind_detail(row, "changed" if i < 11 else "added")
        self.added = self.rows[11]
        self.shadow_rows.append(subject(MODULE.NONZERO, endpoint="https://example.org/existing"))
        for pos, identity in enumerate(sorted(MODULE.OVERLAPS)):
            endpoint = f"https://example.org/existing/{pos}"
            self.shadow_rows.append(subject(str(pos), endpoint=endpoint))
            self.bind_detail({**self.rows[0], "dataset_id": identity, "discovery_url": endpoint}, "changed")
        self.bind_detail({**self.rows[0], "dataset_id": MODULE.NONZERO}, "changed")
        self.bind_shadow()
        self.bind_collector()
        self.source_sha = write_json(self.source_path, self.shadow_rows)

    def bind_detail(self, row, list_diff, **overrides):
        identity = row["dataset_id"]
        detail = {k: row[k] for k in ("catalog_sha256", "resolver_sha256", "page_sha256")}
        record = {"identity": identity, "verified_at": row["verified_at"], "fingerprint": "a" * 64,
                  "detail": {**detail, "urls": [row["discovery_url"]], "kind": "link"}, **overrides}
        data = json.dumps(record).encode()
        address = hashlib.sha256(data).hexdigest()
        (self.root / "details" / f"{address}.json").write_bytes(data)
        row["detail_sha256"] = address
        self.evidence["per_id"][identity] = {
            "verified_at": row["verified_at"], "detail_sha256": address, "list_diff": list_diff,
            "reason": MODULE.REASON, "error": True, "disposition": "needs_review", "detail_kind": "link",
        }

    def bind_evidence(self):
        self.producer["evidence_sha256"] = write_json(self.root / "evidence.json", self.evidence)

    def bind_shadow(self):
        digest = write_json(self.root / "candidate.registry.json", self.shadow_rows)
        self.producer["candidate_registry_sha256"] = self.evidence["candidate_sha256"] = digest
        self.bind_evidence()

    def bind_collector(self, *, snapshot_suffix=b"", refresh_suffix=b""):
        snapshot = json.dumps(self.collector_rows).encode()
        obs = self.producer["observation"]
        obs["list_sha256"] = hashlib.sha256(snapshot).hexdigest()
        snapshot += snapshot_suffix
        refresh = json.dumps({"observed_at": obs["observed_at"],
                              "snapshot": {"sha256": obs["list_sha256"], "bytes": len(snapshot)}}).encode()
        obs["refresh_evidence_sha256"] = hashlib.sha256(refresh).hexdigest()
        with ZipFile(self.collector_archive, "w") as bundle:
            bundle.writestr("candidate.registry.json", snapshot)
            bundle.writestr("upstream-refresh-evidence.json", refresh + refresh_suffix)
        obs["archive_sha256"] = hashlib.sha256(self.collector_archive.read_bytes()).hexdigest()
        self.evidence["observation"].update(obs, artifact_digest_sha256=obs["archive_sha256"])
        self.bind_evidence()

    def validate(self):
        return MODULE.validate(self.contract, self.root, self.source_path, self.hosts,
                               collector_archive=self.collector_archive, registry_sha=self.source_sha)

    def test_accepts_snapshot_with_distinct_gwangjin_boards(self):
        self.assertEqual(self.validate(), 26)
        by_id = {row["dataset_id"]: row["discovery_url"] for row in self.rows}
        self.assertIn("bbsId=B01", by_id["15063655"])
        self.assertIn("bbsId=B02", by_id["15063658"])
        self.assertNotEqual(MODULE.overlap_key(by_id["15063655"]), MODULE.overlap_key(by_id["15063658"]))

    def test_tampered_file_digests_are_rejected(self):
        for label, path in (
            ("evidence", self.root / "evidence.json"),
            ("detail", self.root / "details" / f"{self.rows[0]['detail_sha256']}.json"),
            ("candidate_registry", self.root / "candidate.registry.json"),
            ("source_registry", self.source_path),
            ("collector_archive", self.collector_archive),
        ):
            with self.subTest(label=label):
                data = path.read_bytes()
                path.write_bytes(data + b" ")
                with self.assertRaisesRegex(MODULE.InvalidSnapshot, f"{label}_sha256_mismatch"):
                    self.validate()
                path.write_bytes(data)

    def test_collector_archive_is_required(self):
        self.collector_archive.unlink()
        with self.assertRaises(FileNotFoundError):
            self.validate()

    def test_rejects_tampered_members_even_if_archive_is_rehashed(self):
        for kwargs, reason in (({"snapshot_suffix": b" "}, "collector_snapshot_sha256_mismatch"),
                               ({"refresh_suffix": b" "}, "collector_refresh_evidence_sha256_mismatch")):
            with self.subTest(reason=reason):
                self.bind_collector(**kwargs)
                with self.assertRaisesRegex(MODULE.InvalidSnapshot, reason):
                    self.validate()

    def test_rejects_wrong_collector_artifact_id(self):
        self.producer["observation"]["artifact_id"] = "1"
        with self.assertRaisesRegex(MODULE.InvalidSnapshot, "collector_observation_mismatch"):
            self.validate()

    def test_rejects_wrong_run_attempt(self):
        self.producer["run_attempt"] = 2
        with self.assertRaisesRegex(MODULE.InvalidSnapshot, "producer_run_mismatch"):
            self.validate()

    def test_rejects_wrong_dataset_or_time_even_for_rehashed_record(self):
        row = self.rows[0]
        for key, value in (("identity", "99999999"), ("verified_at", "2026-01-01T00:00:00+00:00")):
            with self.subTest(key=key):
                self.bind_detail(row, "changed", **{key: value})
                self.bind_evidence()
                with self.assertRaisesRegex(MODULE.InvalidSnapshot, "detail_identity_or_time_mismatch"):
                    self.validate()

    def test_rejects_missing_dataset_bound_resolver_digest(self):
        row = self.rows[0]
        row["resolver_sha256"] = None
        self.bind_detail(row, "changed")
        self.bind_evidence()
        with self.assertRaisesRegex(MODULE.InvalidSnapshot, "dataset_bound_link_resolver_required"):
            self.validate()

    def test_rejects_wrong_resolver_subject(self):
        self.rows[0]["resolver_url"] = MODULE.RESOLVER.format("99999999")
        with self.assertRaisesRegex(MODULE.InvalidSnapshot, "candidate_evidence_mismatch"):
            self.validate()

    def test_rejects_unknown_host_and_nonpublic_query(self):
        row = self.rows[0]
        url = row["discovery_url"]
        for value, reason in ((url.replace("data.mafra.go.kr", "example.org"), "link_host_invalid"),
                              (url + "&%61piKey=do-not-print", "link_query_not_public")):
            with self.subTest(reason=reason):
                row["discovery_url"] = value
                self.bind_detail(row, "changed")
                self.bind_evidence()
                with self.assertRaisesRegex(MODULE.InvalidSnapshot, reason) as ctx:
                    self.validate()
                self.assertNotIn("do-not-print", str(ctx.exception))

    def test_rejects_candidate_collision_and_both_registry_collisions(self):
        first, second = self.rows[:2]
        original = second["discovery_url"]
        base, query = first["discovery_url"].split("?", 1)
        collision = base.replace("https:", "http:") + "/?" + "&".join(reversed(query.split("&")))
        second["discovery_url"] = collision
        self.bind_detail(second, "changed")
        self.bind_evidence()
        with self.assertRaisesRegex(MODULE.InvalidSnapshot, "candidate_url_overlap"):
            self.validate()
        second["discovery_url"] = original
        self.bind_detail(second, "changed")
        self.bind_evidence()
        extra = subject("99999999", endpoint=collision)
        self.source_sha = write_json(self.source_path, [*self.shadow_rows, extra])
        with self.assertRaisesRegex(MODULE.InvalidSnapshot, "source_registry_url_overlap"):
            self.validate()
        self.shadow_rows.append(extra)
        self.bind_shadow()
        with self.assertRaisesRegex(MODULE.InvalidSnapshot, "shadow_registry_url_overlap"):
            self.validate()

    def test_rejects_nonzero_shadow_candidate(self):
        row = self.rows[0]
        existing = next(r for r in self.shadow_rows if r["id"] == row["dataset_id"])
        existing["operations"] = [{"endpoint": "https://example.org/unrelated"}]
        self.bind_shadow()
        with self.assertRaisesRegex(MODULE.InvalidSnapshot, "source_not_zero_operation_link"):
            self.validate()

    def test_rejects_wrong_organization_or_code_for_existing_and_added_candidates(self):
        for row in (self.rows[0], self.added):
            for field, value in (("organization", None), ("organization", "Unverified guess"),
                                 ("organization_code", "9876543")):
                with self.subTest(identity=row["dataset_id"], field=field, value=value):
                    original, row[field] = row[field], value
                    with self.assertRaisesRegex(MODULE.InvalidSnapshot, "collector_organization_mismatch"):
                        self.validate()
                    row[field] = original

    def test_rejects_wrong_collector_raw_identity_or_organization(self):
        added = next(row for row in self.collector_rows if row["id"] == self.added["dataset_id"])
        raw = added["source"]["raw"]
        for field, value, reason in (("list_id", "99999999", "source_dataset_identity_mismatch"),
                                     ("api_type", "REST", "source_dataset_identity_mismatch"),
                                     ("org_nm", "Wrong organization", "source_organization_mismatch"),
                                     ("org_cd", None, "collector_organization_mismatch")):
            with self.subTest(field=field):
                original, raw[field] = raw[field], value
                self.bind_collector()
                with self.assertRaisesRegex(MODULE.InvalidSnapshot, reason):
                    self.validate()
                raw[field] = original

    def test_distinguishes_missing_collector_subject_from_empty_shadow_operations(self):
        added = next(row for row in self.collector_rows if row["id"] == self.added["dataset_id"])
        self.collector_rows.remove(added)
        self.bind_collector()
        with self.assertRaisesRegex(MODULE.InvalidSnapshot, "collector_source_subject_missing"):
            self.validate()
        self.collector_rows.append(added)
        self.bind_collector()
        self.shadow_rows.append(added)  # An empty row is still present, not absent.
        self.bind_shadow()
        with self.assertRaisesRegex(MODULE.InvalidSnapshot, "shadow_added_subject_present"):
            self.validate()

    def test_excluded_subject_cannot_replace_candidate(self):
        self.rows[0]["dataset_id"] = MODULE.NONZERO
        with self.assertRaisesRegex(MODULE.InvalidSnapshot, "approved_candidate_set_mismatch"):
            self.validate()
