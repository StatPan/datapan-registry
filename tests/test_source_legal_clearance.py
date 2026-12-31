#!/usr/bin/env python3
"""Unit tests for pure positive whitelist source legal clearance gate."""

from __future__ import annotations

import copy
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
VALIDATOR_PATH = ROOT / "scripts/validate-source-legal-clearance.py"
SPEC = importlib.util.spec_from_file_location(
    "validate_source_legal_clearance", VALIDATOR_PATH
)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


def _load_repo_policy() -> dict:
    return json.loads(
        (ROOT / "policy/source-legal-clearance.v1.json").read_text(encoding="utf-8")
    )


def _copy_sources(target_dir: pathlib.Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    for path in (ROOT / "sources").glob("*.json"):
        (target_dir / path.name).write_text(
            path.read_text(encoding="utf-8"), encoding="utf-8"
        )


class SourceLegalClearanceTests(unittest.TestCase):
    def test_repo_policy_and_profile_validator_pass(self) -> None:
        errors = MOD.validate_clearance(
            policy_path=ROOT / "policy/source-legal-clearance.v1.json",
            schema_path=ROOT / "schemas/datapan.source-legal-clearance.v1.schema.json",
            sources_dir=ROOT / "sources",
        )
        self.assertEqual(errors, [])

        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/validate-source-profiles.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("legal clearance ok", proc.stdout)

    def test_new_institution_profile_without_whitelist_entry_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            sources_dir = tmp_path / "sources"
            _copy_sources(sources_dir)
            sample = json.loads((sources_dir / "ecos.json").read_text(encoding="utf-8"))
            sample["source_id"] = "new_agency"
            (sources_dir / "new_agency.json").write_text(
                json.dumps(sample), encoding="utf-8"
            )
            errors = MOD.validate_clearance(
                policy_path=ROOT / "policy/source-legal-clearance.v1.json",
                schema_path=ROOT / "schemas/datapan.source-legal-clearance.v1.schema.json",
                sources_dir=sources_dir,
            )
            self.assertTrue(
                any("new_agency" in err and "missing" in err for err in errors),
                msg=errors,
            )

    def test_positive_whitelist_rejects_unlisted_modes_licenses_and_missing_evidence(
        self,
    ) -> None:
        base_policy = _load_repo_policy()
        schema_path = ROOT / "schemas/datapan.source-legal-clearance.v1.schema.json"

        def _check(mutator, expected_substr: str) -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = pathlib.Path(tmp)
                sources_dir = tmp_path / "sources"
                _copy_sources(sources_dir)
                policy = copy.deepcopy(base_policy)
                mutator(policy)
                policy_file = tmp_path / "policy.json"
                policy_file.write_text(json.dumps(policy), encoding="utf-8")
                errors = MOD.validate_clearance(
                    policy_path=policy_file,
                    schema_path=schema_path,
                    sources_dir=sources_dir,
                )
                self.assertTrue(
                    any(expected_substr in err for err in errors),
                    msg=f"expected {expected_substr!r} in {errors}",
                )

        # 1. unreviewed source cannot include hosted_derived_layer
        def _mut_unreviewed_hosted(p: dict) -> None:
            p["sources"][1]["allowed_delivery_modes"] = [
                "byo_local",
                "hosted_derived_layer",
            ]

        _check(_mut_unreviewed_hosted, "byo_local")

        # 2. unlisted delivery mode fails schema enum
        def _mut_unlisted_mode(p: dict) -> None:
            p["sources"][0]["allowed_delivery_modes"] = [
                "byo_local",
                "pass_through_proxy",
            ]

        _check(_mut_unlisted_mode, "is not one of")

        # 3. unlisted license fails schema enum
        def _mut_unlisted_license(p: dict) -> None:
            p["sources"][0]["allowed_rights_scope"]["allowed_licenses"] = ["kogl_2"]

        _check(_mut_unlisted_license, "is not one of")

        # 4. hosted_derived_layer requires non-empty allowed_licenses
        def _mut_empty_licenses(p: dict) -> None:
            p["sources"][0]["allowed_rights_scope"]["allowed_licenses"] = []

        _check(_mut_empty_licenses, "non-empty allowed_licenses")

        # 5. hosted_derived_layer requires https:// tos_url and reviewed_at
        def _mut_missing_reviewed_at(p: dict) -> None:
            p["sources"][0]["tos_evidence"]["reviewed_at"] = None

        _check(_mut_missing_reviewed_at, "reviewed_at")

        # 6. missing required attribution field fails
        def _mut_missing_attr_field(p: dict) -> None:
            p["sources"][0]["required_attribution"]["fields"] = [
                "source_provider",
                "dataset_title",
                "observed_at",
                "extra_field",
            ]

        _check(_mut_missing_attr_field, "license_code")

        # 7. negative/extra fields fail strict additionalProperties=false schema
        def _mut_extra_negative_field(p: dict) -> None:
            p["sources"][0]["key_sharing_prohibited"] = True

        _check(_mut_extra_negative_field, "Additional properties are not allowed")

    def test_copy_right_art7_and_non_kogl1_codes_stay_rejected_fail_closed(self) -> None:
        base_policy = _load_repo_policy()
        schema_path = ROOT / "schemas/datapan.source-legal-clearance.v1.schema.json"
        for code in (
            "COPYRIGHT_ART7",
            "copyright_art7",
            "KOGL_1",
            "kogl_2",
            "kogl_3",
            "kogl_4",
        ):
            with self.subTest(code=code):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = pathlib.Path(tmp)
                    sources_dir = tmp_path / "sources"
                    _copy_sources(sources_dir)
                    policy = copy.deepcopy(base_policy)
                    policy["allowed_hosted_licenses"].append(code)
                    policy_file = tmp_path / "policy.json"
                    policy_file.write_text(json.dumps(policy), encoding="utf-8")
                    errors = MOD.validate_clearance(
                        policy_path=policy_file,
                        schema_path=schema_path,
                        sources_dir=sources_dir,
                    )
                    self.assertTrue(
                        any("is not one of" in err for err in errors),
                        msg=errors,
                    )
        self.assertIn("kogl_1", base_policy["allowed_hosted_licenses"])

    def test_unreviewed_source_cannot_claim_any_allowed_license(self) -> None:
        base_policy = _load_repo_policy()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            sources_dir = tmp_path / "sources"
            _copy_sources(sources_dir)
            policy = copy.deepcopy(base_policy)
            unreviewed = next(
                entry for entry in policy["sources"] if entry["clearance_status"] == "unreviewed"
            )
            unreviewed["allowed_rights_scope"]["allowed_licenses"] = ["kogl_1"]
            policy_file = tmp_path / "policy.json"
            policy_file.write_text(json.dumps(policy), encoding="utf-8")
            errors = MOD.validate_clearance(
                policy_path=policy_file,
                schema_path=ROOT / "schemas/datapan.source-legal-clearance.v1.schema.json",
                sources_dir=sources_dir,
            )
            self.assertTrue(
                any("unreviewed sources must restrict allowed_licenses to []" in err for err in errors),
                msg=errors,
            )

    def test_attribution_required_licenses_must_be_subset_of_allowed_licenses(self) -> None:
        base_policy = _load_repo_policy()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            sources_dir = tmp_path / "sources"
            _copy_sources(sources_dir)
            policy = copy.deepcopy(base_policy)
            data_go_kr = next(entry for entry in policy["sources"] if entry["source_id"] == "data_go_kr")
            data_go_kr["allowed_rights_scope"]["allowed_licenses"] = ["unrestricted"]
            policy_file = tmp_path / "policy.json"
            policy_file.write_text(json.dumps(policy), encoding="utf-8")
            errors = MOD.validate_clearance(
                policy_path=policy_file,
                schema_path=ROOT / "schemas/datapan.source-legal-clearance.v1.schema.json",
                sources_dir=sources_dir,
            )
            self.assertTrue(
                any("attribution_required_licenses must be a subset of allowed_licenses" in err for err in errors),
                msg=errors,
            )

    def test_data_go_kr_includes_unrestricted_and_documents_exclusions(self) -> None:
        policy = _load_repo_policy()
        self.assertIn("unrestricted", policy["allowed_hosted_licenses"])
        data_go_kr = next(s for s in policy["sources"] if s["source_id"] == "data_go_kr")
        scope = data_go_kr["allowed_rights_scope"]
        self.assertEqual(scope["allowed_licenses"], ["unrestricted", "kogl_1"])
        self.assertEqual(scope["attribution_required_licenses"], ["kogl_1"])
        rationale = scope["license_exclusion_rationale"]
        for excluded in ("kogl_2", "kogl_3", "kogl_4", "cc_by_nc_sa", "other", "missing"):
            self.assertIn(excluded, rationale)
            self.assertTrue(rationale[excluded].strip())


if __name__ == "__main__":
    unittest.main()
