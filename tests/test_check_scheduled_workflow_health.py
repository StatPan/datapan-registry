#!/usr/bin/env python3
"""Unit tests for scheduled workflow health monitoring."""

from __future__ import annotations

import importlib.util
import json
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
        self.assertEqual(MOD.classify_cadence(["57 * * * *"]), ("hourly", 18))
        self.assertEqual(MOD.classify_cadence(["15 */6 * * *"]), ("hourly", 18))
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
        limits = {w["workflow_file"]: w["max_age_hours"] for w in discovered}
        self.assertEqual(limits["canonical-update-publication-ack.yml"], 6)
        self.assertEqual(limits["source-rights-refresh.yml"], 192)

    def test_ack_stale_after_six_hours_without_rounding(self):
        ack = {"workflow_file": "canonical-update-publication-ack.yml", "workflow_name": "ack",
                  "max_age_hours": 6, "cadence_class": "hourly", "crons": ["57 * * * *"]}
        run = {"event": "schedule", "status": "completed", "conclusion": "success",
               "created_at": "2026-12-23T02:00:00Z"}
        for seconds, expected in [(0, "healthy"), (1, "stale")]:
            now = datetime(2026, 12, 23, 8, 0, seconds, tzinfo=UTC)
            self.assertEqual(MOD.evaluate_workflow(ack, [run], now=now)["health"], expected)
        run["conclusion"] = "failure"
        self.assertEqual(MOD.evaluate_workflow(ack, [run], now=now)["health"], "failing")

    def test_non_ack_still_uses_rounded_hours(self):
        weekly = {"workflow_file": "source-rights-refresh.yml", "workflow_name": "weekly",
                  "max_age_hours": 192, "cadence_class": "weekly", "crons": ["17 21 * * 2"]}
        run = {"event": "schedule", "status": "completed", "conclusion": "success",
               "created_at": "2026-12-20T02:00:00Z"}
        for seconds, expected in [(1, "healthy"), (19, "stale")]:
            now = datetime(2026, 12, 28, 2, 0, seconds, tzinfo=UTC)
            self.assertEqual(MOD.evaluate_workflow(weekly, [run], now=now)["health"], expected)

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
            self.assertFalse(by_file["d-cancel.yml"]["superseded_cancelled_run"])
            self.assertIsNone(by_file["d-cancel.yml"]["workflow_last_modified_at"])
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

    def test_fetch_workflow_runs_backfills_schedule_when_recent_page_is_busy(self) -> None:
        from unittest import mock

        recent_runs = [
            {
                "id": 100 + i,
                "event": "pull_request" if i % 2 == 0 else "push",
                "status": "completed",
                "conclusion": "success",
                "created_at": f"2026-12-25T{20 + (i % 4):02d}:{i:02d}:00Z",
                "html_url": f"https://example.test/runs/{100 + i}",
            }
            for i in range(10)
        ]
        schedule_run = {
            "id": 42,
            "event": "schedule",
            "status": "completed",
            "conclusion": "success",
            "created_at": "2026-12-22T00:46:03Z",
            "html_url": "https://example.test/runs/42",
        }
        calls: list[str] = []

        def fake_check_output(cmd: list[str], **kwargs: object) -> str:
            self.assertEqual(cmd[:2], ["gh", "api"])
            calls.append(cmd[2])
            if "event=schedule" in cmd[2]:
                return json.dumps({"workflow_runs": [schedule_run]})
            return json.dumps({"workflow_runs": recent_runs})

        with mock.patch.object(MOD.subprocess, "check_output", side_effect=fake_check_output):
            runs = MOD.fetch_workflow_runs("StatPan/datapan-registry", "verify-release.yml", limit=10)

        self.assertEqual(len(calls), 2)
        self.assertIn("per_page=10", calls[0])
        self.assertNotIn("event=schedule", calls[0])
        self.assertIn("per_page=10&event=schedule", calls[1])
        self.assertEqual(len(runs), 11)
        self.assertTrue(any(run["id"] == 42 and run["event"] == "schedule" for run in runs))

    def test_fetch_workflow_last_modified_uses_commit_date_and_fails_closed(self) -> None:
        from unittest import mock

        payload = json.dumps(
            [
                {
                    "commit": {
                        "committer": {"date": "2026-12-23T05:48:25Z"},
                        "author": {"date": "2026-12-23T05:48:20Z"},
                    }
                }
            ]
        )
        with mock.patch.object(MOD.subprocess, "check_output", return_value=payload):
            self.assertEqual(
                MOD.fetch_workflow_last_modified("StatPan/datapan-registry", "source-rights-refresh.yml"),
                "2026-12-23T05:48:25Z",
            )
        with mock.patch.object(MOD.subprocess, "check_output", side_effect=OSError("offline")):
            self.assertIsNone(
                MOD.fetch_workflow_last_modified("StatPan/datapan-registry", "source-rights-refresh.yml")
            )

    def test_superseded_cancellation_ignores_only_pre_update_cancelled_run(self) -> None:
        now = datetime(2026, 12, 23, 8, 0, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            wf_dir = pathlib.Path(tmp)
            for name in (
                "a-superseded.yml",
                "b-after.yml",
                "c-unknown.yml",
                "d-stale.yml",
            ):
                (wf_dir / name).write_text(
                    "name: Test\non:\n  schedule:\n    - cron: '0 0 * * 1'\njobs: {}\n",
                    encoding="utf-8",
                )
            runs = {
                "a-superseded.yml": [
                    {
                        "event": "schedule",
                        "status": "completed",
                        "conclusion": "cancelled",
                        "created_at": "2026-12-23T01:00:00Z",
                    }
                ],
                "b-after.yml": [
                    {
                        "event": "schedule",
                        "status": "completed",
                        "conclusion": "cancelled",
                        "created_at": "2026-12-23T06:00:00Z",
                    }
                ],
                "c-unknown.yml": [
                    {
                        "event": "schedule",
                        "status": "completed",
                        "conclusion": "cancelled",
                        "created_at": "2026-12-23T01:00:00Z",
                    }
                ],
                "d-stale.yml": [
                    {
                        "event": "schedule",
                        "status": "completed",
                        "conclusion": "cancelled",
                        "created_at": "2026-12-12T01:00:00Z",
                    }
                ],
            }
            workflow_last_modified = {
                "a-superseded.yml": "2026-12-23T05:48:25Z",
                "b-after.yml": "2026-12-23T05:48:25Z",
                "c-unknown.yml": None,
                "d-stale.yml": "2026-12-23T05:48:25Z",
            }
            report = MOD.build_report(
                workflows_dir=wf_dir,
                repo="StatPan/datapan-registry",
                runs_by_file=runs,
                workflow_last_modified_by_file=workflow_last_modified,
                now=now,
            )
            by_file = {row["workflow_file"]: row for row in report["workflows"]}
            superseded = by_file["a-superseded.yml"]
            self.assertEqual(superseded["health"], "healthy")
            self.assertTrue(superseded["superseded_cancelled_run"])
            self.assertEqual(superseded["workflow_last_modified_at"], "2026-12-23T05:48:25Z")
            self.assertIn("cancelled_run_predates_workflow_update", superseded["reasons"])
            self.assertEqual(by_file["b-after.yml"]["health"], "cancelled")
            self.assertFalse(by_file["b-after.yml"]["superseded_cancelled_run"])
            self.assertEqual(by_file["c-unknown.yml"]["health"], "cancelled")
            self.assertEqual(by_file["d-stale.yml"]["health"], "stale")
            self.assertIn("cancelled_run_predates_workflow_update", MOD.render_markdown(report))

    @staticmethod
    def _write_runs_json(parent: pathlib.Path, data: dict) -> pathlib.Path:
        import json

        p = parent / "runs.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return p


if __name__ == "__main__":
    unittest.main()
