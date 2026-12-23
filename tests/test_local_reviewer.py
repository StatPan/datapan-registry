#!/usr/bin/env python3
"""Unit tests for scripts/local-reviewer.py review and observation-evidence invariants."""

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


def _valid_obs_payload() -> dict:
    return {
        "acceptance_criteria": [
            {
                "criterion": "실제 CLI 실행 결과 확인",
                "command": "python3 scripts/generate-health-coverage-inventory.py --verify-gates",
                "observed_output": '{"status": "ok"}',
                "result": "충족",
                "environment": "real",
            }
        ],
        "falsification_check": {
            "if_wrong_signal": "스냅샷 누락 시 exit 0 또는 inventory drift 오류만 반환",
            "observed": "exit 1 및 'cadence snapshot missing' stderr 출력",
        },
        "code_notes": ["가독성 참고만 기록 — 통과 근거 아님"],
    }


class LocalReviewerInvariantTests(unittest.TestCase):
    def test_parse_verdict_never_treats_missing_or_completed_as_approved(self) -> None:
        self.assertEqual(MOD.parse_verdict(""), ("unverifiable", "관측 불가"))
        self.assertEqual(MOD.parse_verdict("status: completed"), ("unverifiable", "관측 불가"))
        self.assertEqual(MOD.parse_verdict("판정: 확인됨"), ("approved", "확인됨"))
        self.assertEqual(MOD.parse_verdict("판정: 확인 안 됨"), ("changes_requested", "확인 안 됨"))
        self.assertEqual(MOD.parse_verdict("판정: 관측 불가"), ("unverifiable", "관측 불가"))

    def test_verify_merge_enforces_structural_invariants(self) -> None:
        base = {
            "implementer_run_id": "impl-001",
            "reviewer_run_id": "rev-002",
            "head_sha": "abc123",
            "state": "approved",
            "verdict": "확인됨",
        }
        self.assertEqual(MOD.verify_merge_evidence(base, "abc123"), [])
        self.assertTrue(any("equals" in f for f in MOD.verify_merge_evidence(dict(base, reviewer_run_id="impl-001"), "abc123")))
        self.assertTrue(any("head_sha mismatch" in f for f in MOD.verify_merge_evidence(base, "def456")))
        for bad_state in ("request_sent", "reviewing", "result_received", "changes_requested", "unverifiable", "completed"):
            self.assertTrue(MOD.verify_merge_evidence(dict(base, state=bad_state), "abc123"), msg=f"{bad_state} must fail")

    def test_verify_merge_returns_exit_3_on_missing_or_unmet_observation_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = pathlib.Path(tmp) / "review.json"
            base = {
                "implementer_run_id": "impl-001",
                "reviewer_run_id": "rev-002",
                "head_sha": "abc123",
                "state": "approved",
                "verdict": "확인됨",
            }
            valid_obs = _valid_obs_payload()

            # 1. Empty acceptance_criteria (even with code_notes present) -> exit 3
            ev_empty = dict(base, acceptance_criteria=[], falsification_check=valid_obs["falsification_check"], code_notes=["looks clean"])
            ev_path.write_text(json.dumps(ev_empty, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "abc123"]), 3)

            # 2. Missing command -> exit 3
            ev_no_cmd = dict(base, **valid_obs)
            ev_no_cmd["acceptance_criteria"] = [dict(valid_obs["acceptance_criteria"][0], command="")]
            ev_path.write_text(json.dumps(ev_no_cmd, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "abc123"]), 3)

            # 3. Missing observed_output -> exit 3
            ev_no_obs = dict(base, **valid_obs)
            ev_no_obs["acceptance_criteria"] = [dict(valid_obs["acceptance_criteria"][0], observed_output="")]
            ev_path.write_text(json.dumps(ev_no_obs, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "abc123"]), 3)

            # 4. One criterion 미충족 -> exit 3
            ev_unmet = dict(base, **valid_obs)
            ev_unmet["acceptance_criteria"] = [dict(valid_obs["acceptance_criteria"][0], result="미충족")]
            ev_path.write_text(json.dumps(ev_unmet, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "abc123"]), 3)

            # 5. substitute environment without scope_limit -> exit 3
            ev_sub = dict(base, **valid_obs)
            ev_sub["acceptance_criteria"] = [dict(valid_obs["acceptance_criteria"][0], environment="substitute", scope_limit="")]
            ev_path.write_text(json.dumps(ev_sub, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "abc123"]), 3)

            # 6. Missing falsification_check -> exit 3
            ev_no_fals = dict(base, acceptance_criteria=valid_obs["acceptance_criteria"], falsification_check=None)
            ev_path.write_text(json.dumps(ev_no_fals, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "abc123"]), 3)

            # 7. Complete real-observation GO receipt -> exit 0
            ev_ok = dict(base, **valid_obs)
            ev_path.write_text(json.dumps(ev_ok, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "abc123"]), 0)

    def test_start_and_collect_downgrades_unbacked_approval(self) -> None:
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
            self.assertEqual(json.loads(ev_path.read_text(encoding="utf-8"))["state"], "request_sent")

            # Claiming `판정: 확인됨` WITHOUT observation JSON block must downgrade to `확인 안 됨`!
            with (
                mock.patch.object(MOD, "_run_json", return_value=(0, {"manifest": {"status": "completed"}}, "")),
                mock.patch.object(
                    MOD.subprocess,
                    "run",
                    return_value=mock.Mock(returncode=0, stdout=json.dumps({"result": "코드 읽으니 좋아 보임\n판정: 확인됨"}), stderr=""),
                ),
            ):
                self.assertEqual(MOD.main(["collect", "--ticket", "1088", "--evidence", str(ev_path)]), 0)
            ev = json.loads(ev_path.read_text(encoding="utf-8"))
            self.assertEqual(ev["state"], "changes_requested")
            self.assertEqual(ev["verdict"], "확인 안 됨")
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "sha111"]), 1)

            # `completed` WITH valid observation JSON block and `판정: 확인됨` passes matching head_sha.
            obs_text = "```json\n" + json.dumps(_valid_obs_payload(), ensure_ascii=False) + "\n```\n판정: 확인됨"
            with (
                mock.patch.object(MOD, "_run_json", return_value=(0, {"manifest": {"status": "completed"}}, "")),
                mock.patch.object(
                    MOD.subprocess,
                    "run",
                    return_value=mock.Mock(returncode=0, stdout=json.dumps({"result": obs_text}), stderr=""),
                ),
            ):
                self.assertEqual(MOD.main(["collect", "--ticket", "1088", "--evidence", str(ev_path)]), 0)
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "sha111"]), 0)
            self.assertEqual(MOD.main(["verify-merge", "--evidence", str(ev_path), "--head-sha", "sha222"]), 1)


if __name__ == "__main__":
    unittest.main()
