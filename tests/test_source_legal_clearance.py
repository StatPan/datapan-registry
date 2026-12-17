#!/usr/bin/env python3
"""Unit tests for fail-closed institutional legal onboarding clearance gate."""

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
SPEC = importlib.util.spec_from_file_location("validate_source_legal_clearance", VALIDATOR_PATH)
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
        (target_dir / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")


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

    def test_new_institution_profile_without_clearance_fails(self) -> None:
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

    def test_zone_b_requires_verified_tos_hosted_layer_non_prohibited_and_pii_safe(self) -> None:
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

        # 1. pending_review cannot claim zone_b_hosted_eligible
        def _mut_pending_zone_b(p: dict) -> None:
            p["sources"][1]["default_zone"] = "zone_b_hosted_eligible"

        _check(_mut_pending_zone_b, "fail closed")

        # 2. verified but hosted_derived_layer_allowed=False cannot claim zone_b_hosted_eligible
        def _mut_no_hosted(p: dict) -> None:
            p["sources"][0]["tos_and_proxy_boundary"]["hosted_derived_layer_allowed"] = False

        _check(_mut_no_hosted, "hosted_derived_layer_allowed=true")

        # 3. third-party prohibited cannot claim zone_b_hosted_eligible
        def _mut_third_party_prohibited(p: dict) -> None:
            p["sources"][0]["third_party_rights_boundary"]["policy"] = "prohibited"

        _check(_mut_third_party_prohibited, "policy=prohibited")

        # 4. personal_data_blocked cannot claim zone_b_hosted_eligible
        def _mut_pii_blocked(p: dict) -> None:
            p["sources"][0]["privacy_and_scope_boundary"]["pii_risk"] = "personal_data_blocked"

        _check(_mut_pii_blocked, "personal_data_blocked")

        # 5. mixed_per_dataset_fail_closed must keep dataset whitelist required
        def _mut_no_whitelist(p: dict) -> None:
            p["sources"][0]["third_party_rights_boundary"]["requires_dataset_level_whitelist"] = False

        _check(_mut_no_whitelist, "requires_dataset_level_whitelist=true")

        # 6. verified requires tos_reviewed_at
        def _mut_missing_date(p: dict) -> None:
            p["sources"][0]["tos_and_proxy_boundary"]["tos_reviewed_at"] = None

        _check(_mut_missing_date, "tos_reviewed_at")

        # 7. empty attribution_fields when attribution_required=True fails
        def _mut_empty_attr(p: dict) -> None:
            p["sources"][0]["attribution_and_modification_boundary"]["attribution_fields"] = []

        _check(_mut_empty_attr, "attribution_fields")

        # 8. non_government_disclaimer_required=False fails
        def _mut_no_disclaimer(p: dict) -> None:
            p["sources"][0]["privacy_and_scope_boundary"]["non_government_disclaimer_required"] = False

        _check(_mut_no_disclaimer, "non_government_disclaimer_required")


if __name__ == "__main__":
    unittest.main()
