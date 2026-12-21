#!/usr/bin/env python3
"""Unit tests for scripts/reconcile-coverage-evidence-percent.py."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

import jsonschema


ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/reconcile-coverage-evidence-percent.py"
SCHEMA = ROOT / "schemas/datapan.coverage.v1.schema.json"
SAMPLE_REPORT = ROOT / "reports/coverage.json"

SPEC = importlib.util.spec_from_file_location("reconcile_coverage_evidence_percent", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def sample_coverage(*, operations: int, evidence_total: int, pct: int | float, target: int = 10) -> dict:
    data = json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))
    data["summary"]["operations"] = operations
    data["summary"]["callable_operations"] = operations
    data["evidence"]["total"] = evidence_total
    data["evidence"]["verified"] = 1 if evidence_total else 0
    data["evidence"]["failed"] = 1 if evidence_total >= 2 else 0
    data["evidence"]["skipped"] = max(0, evidence_total - 2)
    data["evidence"]["unknown"] = 0
    data["evidence"]["verified_percent"] = 18.7
    data["evidence"]["evidence_operation_percent"] = pct
    data["goals"]["evidence_operation_percent_target"] = target
    data["goals"]["evidence_operation_percent_met"] = pct >= target
    return data


class ReconcileCoverageEvidencePercentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.schema = json.loads(SCHEMA.read_text(encoding="utf-8"))

    def test_append_only_overflow_uses_current_registry_intersection_and_preserves_counts(self) -> None:
        # 4 current operations; 6 verification rows (duplicates + 1 historical removed op)
        # -> naive ratio 6/4 = 150%, current intersection 3/4 = 75.0%.
        registry_ops = {("100", "opA"), ("100", "opB"), ("200", "opC"), ("200", "opD")}
        evidenced_ops = {("100", "opA"), ("100", "opB"), ("200", "opC"), ("999", "removed")}
        coverage = sample_coverage(operations=4, evidence_total=6, pct=108, target=80)

        updated, metrics = MODULE.reconcile(coverage, registry_ops, evidenced_ops, self.schema)
        self.assertEqual(metrics["matched_operations"], 3)
        self.assertEqual(updated["evidence"]["evidence_operation_percent"], 75.0)
        self.assertFalse(updated["goals"]["evidence_operation_percent_met"])
        # Raw counts preserved verbatim.
        self.assertEqual(updated["evidence"]["total"], 6)
        self.assertEqual(updated["evidence"]["verified"], 1)
        self.assertEqual(updated["evidence"]["failed"], 1)
        self.assertEqual(updated["evidence"]["skipped"], 4)
        self.assertEqual(updated["evidence"]["unknown"], 0)
        self.assertEqual(updated["evidence"]["verified_percent"], 18.7)
        self.assertEqual(updated["summary"]["operations"], 4)
        jsonschema.Draft202012Validator(self.schema, format_checker=jsonschema.FormatChecker()).validate(updated)

    def test_caps_at_100_percent_with_extra_historical_and_duplicate_rows(self) -> None:
        registry_ops = {("100", "opA"), ("100", "opB")}
        evidenced_ops = {("100", "opA"), ("100", "opB"), ("999", "old1"), ("999", "old2")}
        coverage = sample_coverage(operations=2, evidence_total=5, pct=250, target=80)

        updated, metrics = MODULE.reconcile(coverage, registry_ops, evidenced_ops, self.schema)
        self.assertEqual(metrics["matched_operations"], 2)
        self.assertEqual(updated["evidence"]["evidence_operation_percent"], 100.0)
        self.assertTrue(updated["goals"]["evidence_operation_percent_met"])
        self.assertEqual(MODULE.compute_evidence_percent(5, 2), 100.0)
        jsonschema.Draft202012Validator(self.schema, format_checker=jsonschema.FormatChecker()).validate(updated)

    def test_zero_operations_returns_zero_percent(self) -> None:
        self.assertEqual(MODULE.compute_evidence_percent(0, 0), 0.0)
        self.assertEqual(MODULE.compute_evidence_percent(10, 0), 0.0)
        coverage = sample_coverage(operations=0, evidence_total=0, pct=0, target=10)
        updated, metrics = MODULE.reconcile(coverage, set(), {("100", "opA")}, self.schema)
        self.assertEqual(metrics["matched_operations"], 0)
        self.assertEqual(updated["evidence"]["evidence_operation_percent"], 0.0)
        self.assertFalse(updated["goals"]["evidence_operation_percent_met"])
        jsonschema.Draft202012Validator(self.schema, format_checker=jsonschema.FormatChecker()).validate(updated)

    def test_cli_check_fails_on_overflow_then_passes_after_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            cov_path = root / "coverage.json"
            reg_path = root / "registry.json"
            ver_path = root / "latest-verification.json"

            cov_path.write_text(
                json.dumps(sample_coverage(operations=4, evidence_total=6, pct=108, target=10), indent=2) + "\n",
                encoding="utf-8",
            )
            reg_path.write_text(
                json.dumps([
                    {"id": "100", "operations": [{"name": "opA"}, {"name": "opB"}]},
                    {"id": "200", "operations": [{"name": "opC"}, {"name": "opD"}]},
                ]),
                encoding="utf-8",
            )
            ver_path.write_text(
                json.dumps({
                    "results": [
                        {"dataset_id": "100", "operation": "opA"},
                        {"dataset_id": "100", "operation": "opA"},
                        {"dataset_id": "100", "operation": "opB"},
                        {"dataset_id": "200", "operation": "opC"},
                        {"dataset_id": "999", "operation": "removed"},
                        {"dataset_id": "999", "operation": "removed"},
                    ]
                }),
                encoding="utf-8",
            )

            base = [
                sys.executable, str(SCRIPT),
                "--coverage", str(cov_path),
                "--registry", str(reg_path),
                "--verification", str(ver_path),
                "--schema", str(SCHEMA),
            ]
            check_before = subprocess.run([*base, "--check"], capture_output=True, text=True, check=False)
            self.assertNotEqual(check_before.returncode, 0)
            self.assertIn("current=108", check_before.stderr)

            write_proc = subprocess.run([*base, "--write"], capture_output=True, text=True, check=False)
            self.assertEqual(write_proc.returncode, 0, msg=write_proc.stderr)
            written = json.loads(cov_path.read_text(encoding="utf-8"))
            self.assertEqual(written["evidence"]["evidence_operation_percent"], 75.0)
            self.assertEqual(written["evidence"]["total"], 6)

            check_after = subprocess.run([*base, "--check"], capture_output=True, text=True, check=False)
            self.assertEqual(check_after.returncode, 0, msg=check_after.stderr)

    def test_rejects_unmaterialized_lfs_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pointer = pathlib.Path(tmp) / "data-go-kr.registry.json"
            pointer.write_text(
                "version https://git-lfs.github.com/spec/v1\noid sha256:0000\nsize 123\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                MODULE.load_registry_operations(pointer)


if __name__ == "__main__":
    unittest.main()
