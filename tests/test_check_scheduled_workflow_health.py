#!/usr/bin/env python3
"""Unit tests for scheduled workflow health monitoring."""

from __future__ import annotations

import importlib.util
import pathlib
import tempfile
import unittest
from datetime import UTC, datetime

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts/check-scheduled-workflow-health.py"
SPEC = importlib.util.spec_from_file_location("check_scheduled_workflow_health", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class ScheduledWorkflowHealthTests(unittest.TestCase):
    def test_classify_cadence(self) -> None:
        self.assertEqual(MOD.classify_cadence(["57 * * * *"]), ("hourly", 3))
        self.assertEqual(MOD.classify_cadence(["15 */6 * * *"]), ("hourly", 3))
        self.assertEqual(MOD.classify_cadence(["17 02 * * *", "37 08 * * *"]), ("multi_daily", 16))
        self.assertEqual(MOD.classify_cadence(["5 21 * * *"]), ("daily", 36))
        self.assertEqual(MOD.classify_cadence(["17 18 * * 1"]), ("weekly", 192))

    def test_discover_excludes_self_and_finds_repo_schedules(self) -> None:
        discovered = MOD.discover_scheduled_workflows(ROOT / ".github/workflows")
        names = [w["workflow_file"] for w in discovered]
        self.assertNotIn("scheduled-workflow-health.yml", names)
        self.assertIn("canonical-update-publication-ack.yml", names)
        self.assertIn("source-rights-refresh.yml", names)
        self.assertGreaterEqual(len(discovered), 11)

    def test_evaluate_detects_failing_cancelled_stale_and_healthy(self) -> None:
        now = datetime(2026, 12, 23, 8, 0, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            wf_dir = pathlib.Path(tmp)
            (wf_dir / "a-ok.yml").write_text(
                "name: OK\non:\n  schedule:\n    - cron: '0 * * * *'\njobs: {}\n",
                encoding="utf-8",
            )
            (wf_dir / "b-fail.yml").write_text(
                "name: Fail\non:\n  schedule:\n    - cron: '0 * * * *'\njobs: {}\n",
                encoding="utf-8",
            )
            (wf_dir / "c-stale.yml").write_text(
                "name: Stale\non:\n  schedule:\n    - cron: '0 0 * * *'\njobs: {}\n",
                encoding="utf-8",
            )
            (wf_dir / "d-cancel.yml").write_text(
                "name: Cancel\non:\n  schedule:\n    - cron: '0 0 * * 1'\njobs: {}\n",
                encoding="utf-8",
            )
            runs = {
                "a-ok.yml": [
                    {"event": "schedule", "status": "completed", "conclusion": "success", "created_at": "2026-12-23T07:00:00Z"}
                ],
                "b-fail.yml": [
                    {"event": "schedule", "status": "completed", "conclusion": "failure", "created_at": "2026-12-23T07:00:00Z"},
                    {"event": "schedule", "status": "completed", "conclusion": "failure", "created_at": "2026-12-23T06:00:00Z"},
                    {"event": "schedule", "status": "completed", "conclusion": "success", "created_at": "2026-12-23T05:00:00Z"},
                ],
                "c-stale.yml": [
                    {"event": "schedule", "status": "completed", "conclusion": "success", "created_at": "2026-12-20T00:00:00Z"}
                ],
                "d-cancel.yml": [
                    {"event": "schedule", "status": "completed", "conclusion": "cancelled", "created_at": "2026-12-23T01:00:00Z"}
                ],
            }
            report = MOD.build_report(workflows_dir=wf_dir, repo="StatPan/datapan-registry", runs_by_file=runs, now=now)
            self.assertFalse(report["all_healthy"])
            self.assertEqual(report["summary"], {"total": 4, "healthy": 1, "failing": 1, "cancelled": 1, "stale": 1})
            by_file = {row["workflow_file"]: row for row in report["workflows"]}
            self.assertEqual(by_file["b-fail.yml"]["consecutive_failures"], 2)
            self.assertEqual(by_file["c-stale.yml"]["health"], "stale")
            self.assertEqual(by_file["d-cancel.yml"]["health"], "cancelled")
            md = MOD.render_markdown(report)
            self.assertIn("Scheduled Workflow Health", md)
            self.assertIn("consecutive_failures=2", md)

            rc = MOD.main(
                [
                    "--workflows-dir",
                    str(wf_dir),
                    "--runs-file",
                    str(self._write_runs_json(wf_dir, runs)),
                    "--now",
                    "2026-12-23T08:00:00Z",
                    "--fail-on-unhealthy",
                ]
            )
            self.assertEqual(rc, 1)

    @staticmethod
    def _write_runs_json(parent: pathlib.Path, data: dict) -> pathlib.Path:
        import json

        p = parent / "runs.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return p


if __name__ == "__main__":
    unittest.main()
