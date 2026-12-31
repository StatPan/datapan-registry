#!/usr/bin/env python3
"""Unit tests for machine-readable health coverage inventory generation."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import pathlib
import tempfile
import unittest

from datetime import UTC, datetime, timedelta

from tests.rights_fixture import catalog_url, snapshot, write_rights

ROOT = pathlib.Path(__file__).resolve().parents[1]
POLICY = ROOT / "policy/source-legal-clearance.v1.json"
SCRIPT_PATH = ROOT / "scripts/generate-health-coverage-inventory.py"
SPEC = importlib.util.spec_from_file_location("generate_health_coverage_inventory", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class HealthCoverageInventoryTests(unittest.TestCase):
    def test_build_inventory_separates_candidates_tracks_replacements_urls_and_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sources_dir = root / "sources"
            sources_dir.mkdir()
            (sources_dir / "data_go_kr.json").write_text(
                json.dumps({"source_id": "data_go_kr", "provider": "data.go.kr", "status": "active"}),
                encoding="utf-8",
            )
            (sources_dir / "kosis.json").write_text(
                json.dumps(
                    {
                        "source_id": "kosis",
                        "provider": "KOSIS",
                        "status": "candidate",
                        "references": {"last_reviewed_at": "2026-06-29"},
                        "catalogue": {"update_cadence": "source-dependent"},
                    }
                ),
                encoding="utf-8",
            )
            reg_path = root / "registry.json"
            reg_path.write_text(
                json.dumps(
                    [
                        {
                            "id": "15158701",
                            "title": "한국소비자원_생필품 가격 정보_GW",
                            "organization": "한국소비자원",
                            "operations": [
                                {
                                    "name": "op1",
                                    "endpoint": "https://api.example.com/v1/op1",
                                    "response_params": [{"name": "resultCode"}],
                                },
                                {"name": "op2"},
                            ],
                            "source": {
                                "raw": {
                                    "api_type": "REST",
                                    "update_cycle": "월간",
                                    "updated_at": "2026-12-01",
                                    "is_list_deleted": "N",
                                }
                            },
                        },
                        {
                            "provider": "data.go.kr",
                            "id": "15000002",
                            "title": "테스트 LINK (스냅샷주기+무스펙)",
                            "organization": "기관B",
                            "operations": [],
                            "source": {
                                "system": "data.go.kr",
                                "url": catalog_url("15000002"),
                                "raw": {
                                    "api_type": "LINK",
                                    "updated_at": "2026-11-01",
                                    "is_list_deleted": "N",
                                }
                            },
                        },
                        {
                            "id": "15000003",
                            "title": "테스트 REST (추정주기+채울수있는스키마누락)",
                            "organization": "기관C",
                            "operations": [{"name": "op_no_url"}],
                            "source": {
                                "raw": {
                                    "api_type": "REST",
                                    "updated_at": "2026-10-01",
                                    "is_list_deleted": "N",
                                }
                            },
                        },
                        {
                            "id": "15000004",
                            "title": "테스트 LINK (스키마채우기불가)",
                            "organization": "기관D",
                            "operations": [{"name": "link_op", "url": "https://example.org/doc"}],
                            "source": {
                                "raw": {
                                    "api_type": "LINK",
                                    "update_cycle": "일간",
                                    "updated_at": "2026-09-01",
                                    "is_list_deleted": "N",
                                }
                            },
                        },
                        {
                            "id": "15001189",
                            "title": "테스트 REST (full_url 공백URL)",
                            "organization": "기관E",
                            "operations": [{"name": "op_ws", "full_url": "http://data.jeju.go.kr/rest/ jejurest"}],
                            "source": {
                                "raw": {
                                    "api_type": "REST",
                                    "update_cycle": "일간",
                                    "updated_at": "2026-10-01",
                                    "is_list_deleted": "N",
                                }
                            },
                        },
                        {
                            "id": "3043385",
                            "title": "테스트 삭제 API (대체있음)",
                            "organization": "한국소비자원",
                            "operations": [{"name": "old_op", "endpoint": "http://openapi.price.go.kr/old"}],
                            "source": {
                                "raw": {
                                    "api_type": "REST",
                                    "update_cycle": "일간",
                                    "updated_at": "2026-01-20",
                                    "is_list_deleted": "Y",
                                }
                            },
                        },
                        {
                            "id": "15000006",
                            "title": "테스트 REST (선언주기)",
                            "organization": "기관F",
                            "operations": [{"name": "op_ok", "endpoint": "https://api.example.com/ok", "response_params": [{"name": "id"}]}],
                            "source": {"raw": {"api_type": "REST", "update_cycle": "일간", "updated_at": "2026-12-01", "is_list_deleted": "N"}},
                        },
                        {
                            "id": "15000007",
                            "title": "테스트 REST (선언주기)",
                            "organization": "기관F",
                            "operations": [{"name": "op_ok", "endpoint": "https://api.example.com/ok", "response_params": [{"name": "id"}]}],
                            "source": {"raw": {"api_type": "REST", "update_cycle": "일간", "updated_at": "2026-12-01", "is_list_deleted": "N"}},
                        },
                        {
                            "id": "15000008",
                            "title": "테스트 REST (선언주기)",
                            "organization": "기관F",
                            "operations": [{"name": "op_ok", "endpoint": "https://api.example.com/ok", "response_params": [{"name": "id"}]}],
                            "source": {"raw": {"api_type": "REST", "update_cycle": "일간", "updated_at": "2026-12-01", "is_list_deleted": "N"}},
                        },
                        {
                            "id": "15000009",
                            "title": "테스트 REST (선언주기)",
                            "organization": "기관F",
                            "operations": [{"name": "op_ok", "endpoint": "https://api.example.com/ok", "response_params": [{"name": "id"}]}],
                            "source": {"raw": {"api_type": "REST", "update_cycle": "일간", "updated_at": "2026-12-01", "is_list_deleted": "N"}},
                        },
                    ]
                ),
                encoding="utf-8",
            )
            clearance_path = root / "clearance.json"
            clearance_path.write_bytes(POLICY.read_bytes())
            probe_path = root / "probes.json"
            probe_path.write_text(
                json.dumps({"entries": [{"aliases": {"dataset_id": "15158701"}}]}),
                encoding="utf-8",
            )
            snapshot_path = root / "cadence-snapshot.json"
            snapshot_path.write_text(
                json.dumps(
                    {
                        "schema_version": "datapan.cadence-snapshot.v1",
                        "snapshot_version": "2026.12.23-cadence-v1",
                        "generated_at": "2026-12-23T05:33:26Z",
                        "source_runs": ["51227414599"],
                        "entries": {
                            "15000002": {
                                "update_cycle": "일간",
                                "modified_at": "2026-12-10",
                                "observed_at": "2026-12-23T03:00:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            rights_path = root / "source-rights.json"
            restricted = snapshot([{
                "spec_id": "15000002", "update_cycle": "분기", "modified_at": "2026-12-15",
                "license_code": "kogl_4", "commercial_ok": False, "derivative_ok": False,
                "third_party_rights": False,
            }])
            write_rights(rights_path, json.dumps(restricted))
            replacements_path = root / "replacements.json"
            replacements_path.write_text(
                json.dumps(
                    {
                        "datasets": {
                            "3043385": {
                                "replacement_dataset_id": "data_go_kr:15158701",
                                "status": "replaced",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            inv = MOD.build_inventory(
                sources_dir=sources_dir,
                registry_path=reg_path,
                clearance_path=clearance_path,
                probe_catalog_path=probe_path,
                cadence_snapshot_path=snapshot_path,
                deleted_replacements_path=replacements_path,
                source_rights_path=rights_path,
                registry_recorded_at="2026-12-21T01:54:52+09:00",
            )
            # Candidate source is separated out of dataset entries[].
            self.assertEqual(len(inv["entries"]), 10)
            self.assertEqual({row["public_scope"] for row in inv["entries"]}, {"unreviewed_byo_local"})
            self.assertEqual(len(inv["candidate_sources"]), 1)
            self.assertEqual(inv["candidate_sources"][0]["id"], "kosis")
            self.assertEqual(inv["candidate_sources"][0]["sweep_eligibility"], "excluded_candidate")
            self.assertEqual(inv["candidate_sources"][0]["metadata_reviewed_at"], "2026-06-29")
            self.assertEqual(inv["summary"]["candidate_sources_count"], 1)
            self.assertEqual(inv["summary"]["total_registered_entries"], 10)

            by_id = {e["id"]: e for e in inv["entries"]}
            self.assertNotIn("kosis", by_id)

            # --source-rights overrides snapshot (quarterly beats daily) + unregistered LINK no_spec.
            self.assertEqual(by_id["data_go_kr:15000002"]["update_cadence"], "분기")
            self.assertEqual(by_id["data_go_kr:15000002"]["cadence_days"], 90)
            self.assertEqual(by_id["data_go_kr:15000002"]["cadence_source"], "source_declared")
            self.assertEqual(by_id["data_go_kr:15000002"]["source_declared_updated_at"], "2026-12-15")
            self.assertEqual(by_id["data_go_kr:15000002"]["response_schema_status"], "missing_no_spec")
            self.assertEqual(by_id["data_go_kr:15000002"]["no_spec_classification"], "unregistered_link")

            # Inferred REST cadence + fillable missing schema.
            self.assertEqual(by_id["data_go_kr:15000003"]["update_cadence"], "추정:실시간")
            self.assertTrue(by_id["data_go_kr:15000003"]["cadence_is_inferred"])
            self.assertEqual(by_id["data_go_kr:15000003"]["response_schema_status"], "missing_fillable")

            # Fallback `url` and `full_url` fields are counted & audited identically.
            self.assertEqual(by_id["data_go_kr:15000004"]["callable_operations_count"], 1)
            self.assertEqual(by_id["data_go_kr:15000004"]["response_schema_status"], "missing_unfillable_link")
            self.assertEqual(by_id["data_go_kr:15001189"]["url_defects"], ["whitespace_in_url"])

            # Deleted entry replacement policy links to active dataset.
            self.assertEqual(by_id["data_go_kr:3043385"]["replacement_dataset_id"], "data_go_kr:15158701")
            self.assertEqual(by_id["data_go_kr:3043385"]["replacement_status"], "replaced")
            self.assertEqual(by_id["data_go_kr:3043385"]["sweep_eligibility"], "excluded_deleted")
            self.assertEqual(inv["summary"]["cadence_breakdown"]["declared_count"], 9)
            self.assertEqual(inv["summary"]["cadence_breakdown"]["inferred_count"], 1)
            self.assertEqual(
                inv["summary"]["url_defect_breakdown"],
                {"whitespace_in_url": {"dataset_count": 1, "dataset_ids": ["data_go_kr:15001189"]}},
            )

            # Coded pass/fail gates pass on clean inventory.
            self.assertEqual(MOD.assert_inventory_gates(inv, require_cadence_snapshot=True), [])

            # Coded pass/fail gates reject missing replacement target, candidate leak, and empty cadence.
            bad_inv = json.loads(json.dumps(inv))
            bad_inv["entries"].append({"id": "kosis", "status": "candidate"})
            bad_del = next(e for e in bad_inv["entries"] if e["id"] == "data_go_kr:3043385")
            bad_del["replacement_dataset_id"] = "data_go_kr:99999999"
            bad_inv["summary"]["field_fill_rates"]["update_cadence"]["empty"] = 1
            failures = MOD.assert_inventory_gates(bad_inv, require_cadence_snapshot=True)
            self.assertTrue(any("candidate rows" in f for f in failures))
            self.assertTrue(any("replacement_dataset_id not active" in f for f in failures))
            self.assertTrue(any("update_cadence empty count" in f for f in failures))

            # CLI --verify-gates must fail exit 1 when cadence snapshot file is missing (no bypass!).
            out_path = root / "inventory.json"
            out_path.write_text(json.dumps(inv, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
            missing_snap = root / "does-not-exist.json"
            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                rc = MOD.main(
                    [
                        "--verify-gates",
                        "--sources-dir",
                        str(sources_dir),
                        "--registry",
                        str(reg_path),
                        "--clearance",
                        str(clearance_path),
                        "--probe-catalog",
                        str(probe_path),
                        "--cadence-snapshot",
                        str(missing_snap),
                        "--deleted-replacements",
                        str(replacements_path),
                        "--output",
                        str(out_path),
                        "--registry-recorded-at",
                        "2026-12-21T01:54:52+09:00",
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertIn("cadence snapshot missing", stderr_buf.getvalue())
            self.assertNotIn("inventory drift", stderr_buf.getvalue())

    def test_cli_requires_pinned_current_snapshot_bound_to_dataset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            root = pathlib.Path(tmp)
            registry, rights, output = root / "registry.json", root / "rights.json", root / "out.json"
            dataset = {
                "id": "15000002", "title": "example", "provider": "data.go.kr",
                "source": {"system": "data.go.kr", "url": catalog_url("15000002")},
            }
            registry.write_text(json.dumps([dataset]))
            doc = snapshot([{
                "spec_id": "15000002", "license_code": "kogl_1", "commercial_ok": True,
                "derivative_ok": True, "third_party_rights": False,
            }])
            stamp = doc["generated_at"]
            args = ["--registry", str(registry), "--source-rights", str(rights), "--output", str(output),
                    "--generated-at", stamp, "--registry-recorded-at", stamp, "--sources-dir", str(root / "sources"),
                    "--clearance", str(POLICY)]
            write_rights(rights, json.dumps(doc))
            self.assertEqual(MOD.main(["--write", *args]), 0)
            self.assertEqual(MOD.main(["--check", *args]), 0)
            original = output.read_bytes()
            inventory = json.loads(original)
            self.assertEqual(inventory["source_rights_sha256"], hashlib.sha256(rights.read_bytes()).hexdigest())
            self.assertEqual(inventory["entries"][0]["public_scope"], "cleared_whitelist:unrestricted,kogl_1")
            wrong_row = doc["entries"][0] | {"source_url": catalog_url("15000003")}
            for case, bad, error in (
                ("missing digest", doc, "missing source-rights digest"),
                ("wrong digest", doc, "source-rights digest mismatch"),
                ("missing metadata", {"entries": doc["entries"]}, "invalid source-rights v1 snapshot"),
                ("expired", doc | {"expires_at": stamp}, "expired source rights"),
                ("wrong URL", doc | {"entries": [wrong_row]}, "conflicting rights source_url"),
            ):
                write_rights(rights, json.dumps(bad))
                if case == "missing digest":
                    (root / "rights.json.sha256").unlink()
                elif case == "wrong digest":
                    rights.write_bytes(rights.read_bytes() + b" ")
                for mode in ("--write", "--check", "--verify-gates"):
                    with self.subTest(case=case, mode=mode):
                        with self.assertRaisesRegex(ValueError, error):
                            MOD.main([mode, *args])
                        self.assertEqual(output.read_bytes(), original)

            write_rights(rights, json.dumps(doc))
            for patch in ({"provider": "open_assembly"}, {"source_id": "open_assembly"},
                          {"source": dataset["source"] | {"system": "open_assembly"}}):
                registry.write_text(json.dumps([dataset | patch]))
                with self.subTest(patch=patch), self.assertRaisesRegex(ValueError, "conflicting"):
                    MOD.main(["--write", *args])
            registry.write_text(json.dumps([dataset]))
            past = datetime.now(UTC) - timedelta(hours=2)
            expired = (past + timedelta(hours=1)).isoformat()
            backdated = snapshot(doc["entries"], past.isoformat())
            write_rights(rights, json.dumps(backdated | {"expires_at": expired}))
            args[args.index("--generated-at") + 1] = past.isoformat()
            with self.assertRaisesRegex(ValueError, "expired source rights"):
                MOD.main(["--write", *args])
            self.assertEqual(output.read_bytes(), original)
            write_rights(rights, json.dumps(backdated))
            registry.write_text(json.dumps([dataset | {"expires_at": expired}]))
            self.assertEqual(MOD.main(["--write", *args]), 0)
            self.assertEqual(json.loads(output.read_bytes())["entries"][0]["public_scope"], "unreviewed_byo_local")

    def test_dataset_scope_requires_current_explicit_rights(self) -> None:
        scope = "cleared_whitelist:unrestricted,kogl_1"
        now = "2026-12-23T02:20:00Z"
        rights = {
            "provider": "data.go.kr", "observed_at": now, "license_code": "kogl_1",
            "fetch_status": "ok", "is_free": True, "commercial_ok": True,
            "derivative_ok": True, "third_party_rights": False,
        }
        self.assertEqual(MOD._dataset_public_scope(scope, rights, {}, now), scope)
        for key in rights:
            incomplete = rights.copy()
            del incomplete[key]
            self.assertEqual(MOD._dataset_public_scope(scope, incomplete, {}, now), "unreviewed_byo_local")
        for patch in (
            {"license_code": None}, {"license_code": ""}, {"license_code": "unknown"},
            {"license_code": "kogl_4"}, {"third_party_rights": True}, {"provider": "open_assembly"},
            {"observed_at": "unverified"}, {"observed_at": "2025-01-01T00:00:00Z"},
        ):
            with self.subTest(patch=patch):
                self.assertEqual(MOD._dataset_public_scope(scope, rights | patch, {}, now), "unreviewed_byo_local")

    def test_invalid_clearance_never_grants_public_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "policy.json"
            for case in ("missing", "null", "false", "tos", "global"):
                with self.subTest(case=case):
                    policy = json.loads(POLICY.read_bytes())
                    entry = next(row for row in policy["sources"] if row["source_id"] == "data_go_kr")
                    scope = entry["allowed_rights_scope"]
                    if case == "global":
                        del policy["default_delivery_modes"]
                    elif case == "tos":
                        entry["tos_evidence"]["reviewed_at"] = None
                    elif case == "missing":
                        del scope["require_third_party_rights_clear"]
                    else:
                        scope["require_third_party_rights_clear"] = False if case == "false" else None
                    path.write_text(json.dumps(policy), encoding="utf-8")
                    rows, _ = MOD._load_clearance(path)
                    self.assertEqual(MOD._public_scope_for_source(rows.get("data_go_kr")), "unreviewed_byo_local")
                    if case != "global":
                        self.assertEqual(MOD._public_scope_for_source(entry), "unreviewed_byo_local")

    def test_public_scope_requires_cleared_hosted_and_explicit_allowed_licenses(self) -> None:
        self.assertEqual(MOD._public_scope_for_source(None), "unreviewed_byo_local")
        self.assertEqual(
            MOD._public_scope_for_source(MOD._load_clearance(POLICY)[0]["data_go_kr"]),
            "cleared_whitelist:unrestricted,kogl_1",
        )
        for malformed in (
            *(
                {
                    "clearance_status": "cleared",
                    "allowed_delivery_modes": ["hosted_derived_layer"],
                    "allowed_rights_scope": {"allowed_licenses": ["kogl_1", code]},
                }
                for code in (None, "unknown", "kogl_4", "KOGL_1", "COPYRIGHT_ART7")
            ),
            {"clearance_status": "cleared", "allowed_delivery_modes": ["hosted_derived_layer"]},
            {
                "clearance_status": "cleared",
                "allowed_delivery_modes": ["hosted_derived_layer"],
                "allowed_rights_scope": {},
            },
            {
                "clearance_status": "cleared",
                "allowed_delivery_modes": ["hosted_derived_layer"],
                "allowed_rights_scope": {"allowed_licenses": []},
            },
            {
                "clearance_status": "cleared",
                "allowed_delivery_modes": ["hosted_derived_layer"],
                "allowed_rights_scope": {"allowed_licenses": [""]},
            },
            {
                "clearance_status": "cleared",
                "allowed_delivery_modes": ["hosted_derived_layer"],
                "allowed_rights_scope": {"allowed_licenses": "kogl_1"},
            },
            {
                "clearance_status": "unreviewed",
                "allowed_delivery_modes": ["byo_local", "hosted_derived_layer"],
                "allowed_rights_scope": {"allowed_licenses": ["kogl_1"]},
            },
            {
                "clearance_status": "cleared",
                "allowed_delivery_modes": ["byo_local"],
                "allowed_rights_scope": {"allowed_licenses": ["kogl_1"]},
            },
        ):
            with self.subTest(malformed=malformed):
                self.assertEqual(
                    MOD._public_scope_for_source(malformed), "unreviewed_byo_local"
                )


if __name__ == "__main__":
    unittest.main()
