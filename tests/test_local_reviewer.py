#!/usr/bin/env python3
"""Unit tests for scripts/local-reviewer.py review invariants."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/local-reviewer.py"
SPEC = importlib.util.spec_from_file_location("local_reviewer", SCRIPT)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class LocalReviewerInvariantTests(unittest.TestCase):
    def test_parse_verdict_never_treats_missing_or_completed_as_approved(self) -> None:
        self.fail("intentional review-gate conformance CI probe")
        self.assertEqual(MOD.parse_verdict(""), ("unverifiable", "관측 불가"))
        self.assertEqual(MOD.parse_verdict("status: completed"), ("unverifiable", "관측 불가"))
        self.assertEqual(MOD.parse_verdict("판정: 확인됨"), ("approved", "확인됨"))
        self.assertEqual(MOD.parse_verdict("판정: 확인 안 됨"), ("changes_requested", "확인 안 됨"))
        self.assertEqual(MOD.parse_verdict("판정: 관측 불가"), ("unverifiable", "관측 불가"))

    def test_verify_merge_enforces_all_four_invariants(self) -> None:
        base = {
            "implementer_run_id": "impl-001",
            "reviewer_run_id": "rev-002",
            "head_sha": "abc123",
            "state": "approved",
            "verdict": "확인됨",
        }
        self.assertEqual(MOD.verify_merge_evidence(base, "abc123"), [])

        # Same run ID fails.
        same_id = dict(base, reviewer_run_id="impl-001")
        self.assertTrue(any("equals" in f for f in MOD.verify_merge_evidence(same_id, "abc123")))

        # Head mismatch fails.
        self.assertTrue(any("head_sha mismatch" in f for f in MOD.verify_merge_evidence(base, "def456")))

        # Non-approval states including `completed` all fail.
        for bad_state in ("request_sent", "reviewing", "result_received", "changes_requested", "unverifiable", "completed"):
            ev = dict(base, state=bad_state)
            self.assertTrue(MOD.verify_merge_evidence(ev, "abc123"), msg=f"{bad_state} must fail")

    def test_start_and_collect_distinguish_reviewing_completed_and_unverifiable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = pathlib.Path(tmp) / "review.json"
            with mock.patch.object(
                MOD,
                "_run_json",
                return_value=(0, {"manifest": {"run_id": "rev-999", "status": "running", "executor": "codex"}}, ""),
            ):
                rc = MOD.main(
                    [
                        "start",
                        "--ticket",
                        "1088",
                        "--pr",
                        "1089",
                        "--head-sha",
                        "sha111",
                        "--implementer-run-id",
                        "impl-111",
                        "--evidence",
                        str(ev_path),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            ev = json.loads(ev_path.read_text(encoding="utf-8"))
            self.assertEqual(ev["state"], "request_sent")

            # Running status transitions to `reviewing`.
            with mock.patch.object(
                MOD,
                "_run_json",
                return_value=(0, {"manifest": {"status": "running"}}, ""),
            ):
                self.assertEqual(MOD.main(["collect", "--ticket", "1088", "--evidence", str(ev_path)]), 0)
            self.assertEqual(json.loads(ev_path.read_text(encoding="utf-8"))["state"], "reviewing")

            # `completed` without explicit verdict maps to `unverifiable`, NOT `approved`.
            with (
                mock.patch.object(MOD, "_run_json", return_value=(0, {"manifest": {"status": "completed"}}, "")),
                mock.patch.object(
                    MOD.subprocess,
                    "run",
                    return_value=mock.Mock(returncode=0, stdout=json.dumps({"result": "looks finished"}), stderr=""),
                ),
            ):
                self.assertEqual(MOD.main(["collect", "--ticket", "1088", "--evidence", str(ev_path)]), 0)
            ev = json.loads(ev_path.read_text(encoding="utf-8"))
            self.assertEqual(ev["state"], "unverifiable")
            self.assertEqual(ev["verdict"], "관측 불가")
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "sha111"]), 1)

            # `completed` WITH explicit `판정: 확인됨` transitions to `approved` and passes matching head_sha.
            with (
                mock.patch.object(MOD, "_run_json", return_value=(0, {"manifest": {"status": "completed"}}, "")),
                mock.patch.object(
                    MOD.subprocess,
                    "run",
                    return_value=mock.Mock(returncode=0, stdout=json.dumps({"result": "요약\n판정: 확인됨"}), stderr=""),
                ),
            ):
                self.assertEqual(MOD.main(["collect", "--ticket", "1088", "--evidence", str(ev_path)]), 0)
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "sha111"]), 0)
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "sha222"]), 1)


if __name__ == "__main__":
    unittest.main()
