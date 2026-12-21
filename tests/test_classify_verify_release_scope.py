"""Unit tests for fail-closed 3-tier verify-release.yml scope classification."""

from __future__ import annotations

import importlib.util
import pathlib
import unittest
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_classifier() -> Any:
    path = ROOT / "scripts" / "classify-verify-release-scope.py"
    spec = importlib.util.spec_from_file_location("classify_verify_release_scope", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CLASSIFIER = _load_classifier()


class TestClassifyVerifyReleaseScope(unittest.TestCase):
    def test_non_pr_events_always_run_full(self) -> None:
        for event in ("push", "schedule", "workflow_dispatch"):
            res = CLASSIFIER.classify_scope(
                event_name=event,
                changed_files=["docs/source-rights.md"],
            )
            self.assertEqual(res["mode"], "full", event)

    def test_empty_changed_files_fails_closed_to_full(self) -> None:
        res = CLASSIFIER.classify_scope(event_name="pull_request", changed_files=[])
        self.assertEqual(res["mode"], "full")
        self.assertEqual(res["reason"], "empty_changed_files_fail_closed")

    def test_force_full_overrides_docs_and_allowlisted_pr(self) -> None:
        for files in (["README.md"], ["scripts/collect-data-go-kr-source-rights.py"]):
            res = CLASSIFIER.classify_scope(
                event_name="pull_request",
                changed_files=files,
                force_full=True,
            )
            self.assertEqual(res["mode"], "full")
            self.assertEqual(res["reason"], "force_full_requested")

    def test_docs_only_markdown_pr_uses_docs_lane(self) -> None:
        res = CLASSIFIER.classify_scope(
            event_name="pull_request",
            changed_files=[
                "README.md",
                "AGENTS.md",
                "docs/source-rights.md",
                "docs/nested/notes.md",
            ],
        )
        self.assertEqual(res["mode"], "docs")
        self.assertEqual(res["reason"], "docs_only_markdown_changes")
        self.assertEqual(res["full_trigger_files"], [])
        self.assertEqual(res["selected_tests"], [])

    def test_canonical_docs_json_forces_full(self) -> None:
        for path in (
            "docs/release-ledger-goal-completion-audit.json",
            "docs/release-ledger-ownership.json",
        ):
            res = CLASSIFIER.classify_scope(
                event_name="pull_request",
                changed_files=[path],
            )
            self.assertEqual(res["mode"], "full", path)
            self.assertEqual(res["full_trigger_files"], [path])

    def test_standalone_source_rights_and_docs_pr_uses_fast_lane(self) -> None:
        res = CLASSIFIER.classify_scope(
            event_name="pull_request",
            changed_files=[
                "scripts/collect-data-go-kr-source-rights.py",
                "scripts/build-public-catalog-index.py",
                "tests/test_source_rights_refresh.py",
                ".github/workflows/source-rights-refresh.yml",
                "docs/source-rights.md",
            ],
        )
        self.assertEqual(res["mode"], "fast")
        self.assertEqual(res["full_trigger_files"], [])
        self.assertEqual(res["changed_tests"], ["tests/test_source_rights_refresh.py"])
        self.assertEqual(res["selected_tests"], ["tests/test_source_rights_refresh.py"])

    def test_script_change_auto_maps_matching_unit_test_in_fast_lane(self) -> None:
        res = CLASSIFIER.classify_scope(
            event_name="pull_request",
            changed_files=["scripts/catalogue_verified_promotion.py"],
        )
        self.assertEqual(res["mode"], "fast")
        self.assertEqual(res["changed_tests"], [])
        self.assertEqual(res["selected_tests"], ["tests/test_catalogue_verified_promotion.py"])

        res_cov = CLASSIFIER.classify_scope(
            event_name="pull_request",
            changed_files=["scripts/reconcile-coverage-evidence-percent.py"],
        )
        self.assertEqual(res_cov["mode"], "fast")
        self.assertEqual(res_cov["selected_tests"], ["tests/test_reconcile_coverage_evidence_percent.py"])

    def test_koreaconnect_catalog_pr_uses_fast_lane_and_push_runs_full(self) -> None:
        files = [
            "scripts/collect-koreaconnect-catalog.py",
            "tests/test_koreaconnect_catalog.py",
        ]
        pr_res = CLASSIFIER.classify_scope(event_name="pull_request", changed_files=files)
        self.assertEqual(pr_res["mode"], "fast")
        self.assertEqual(pr_res["changed_tests"], ["tests/test_koreaconnect_catalog.py"])
        self.assertEqual(pr_res["selected_tests"], ["tests/test_koreaconnect_catalog.py"])
        push_res = CLASSIFIER.classify_scope(event_name="push", changed_files=files)
        self.assertEqual(push_res["mode"], "full")

    def test_canonical_artifact_or_workflow_change_forces_full(self) -> None:
        canonical_cases = [
            ["manifest.json"],
            ["schemas/datapan.source-rights.v1.schema.json"],
            ["data/provider-index.json"],
            ["reports/latest-verification.json"],
            [".github/workflows/verify-release.yml"],
            ["scripts/materialize-canonical-registry.py"],
        ]
        for files in canonical_cases:
            res = CLASSIFIER.classify_scope(event_name="pull_request", changed_files=files)
            self.assertEqual(res["mode"], "full", files)
            self.assertTrue(res["full_trigger_files"], files)


if __name__ == "__main__":
    unittest.main()
