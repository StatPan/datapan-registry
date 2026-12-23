#!/usr/bin/env python3
"""Unit tests for scripts/local-reviewer.py review and observation-evidence invariants."""

from __future__ import annotations

import base64
import contextlib
import copy
import importlib.util
import io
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

REPO = "StatPan/datapan-registry"
PR = 1089
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
BASE = "1" * 40
OTHER_BASE = "2" * 40
GATE_PATH = "config/independent-review-gate.v1.json"


def _valid_policy() -> str:
    return json.dumps(
        {
            "schema_version": "independent-review-gate/v1",
            "policy": "required_or_recorded_independent",
            "allowed_recorders": ["StatPan"],
            "allowed_base_branches": ["main"],
        },
        indent=2,
    )


def _policy_contents(text: str | None = None) -> str:
    raw = _valid_policy() if text is None else text
    encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
    return json.dumps(
        {
            "type": "file",
            "path": GATE_PATH,
            "encoding": "base64",
            "content": encoded,
        }
    )


def _receipt(**overrides: object) -> dict:
    receipt = {
        "schema_version": "gira-independent-review/v1",
        "repository": REPO,
        "pull_request": PR,
        "head_sha": HEAD,
        "base_ref": "main",
        "base_sha": BASE,
        "verdict": "GO",
        "reviewer": {"id": "reviewer-run-1", "kind": "ai", "run_ref": "gira-run:rev-1"},
        "implementer": {"id": "implementer-run-1", "kind": "ai", "run_ref": "gira-run:impl-1"},
        "recorder": "StatPan",
        "independent": True,
        "evidence_refs": [f"https://github.com/{REPO}/pull/{PR}"],
        "findings": [],
        "limitations": ["Reviewer result recorded as a Gira independent review receipt."],
    }
    for key, value in overrides.items():
        receipt[key] = copy.deepcopy(value)
    return receipt


def _receipt_body(receipt: dict | None = None) -> str:
    payload = _receipt() if receipt is None else receipt
    return MOD.INDEPENDENT_REVIEW_MARKER + "\n" + json.dumps(payload, ensure_ascii=False)


def _review(
    review_id: int = 501,
    *,
    state: str = "COMMENTED",
    commit_id: str = HEAD,
    login: str = "StatPan",
    submitted_at: str = "2026-12-23T10:00:00Z",
    body: str | None = None,
) -> dict:
    return {
        "id": review_id,
        "state": state,
        "commit_id": commit_id,
        "user": {"login": login},
        "submitted_at": submitted_at,
        "body": _receipt_body() if body is None else body,
    }


class FakeGh:
    """Deterministic gh CLI double that records every API call."""

    def __init__(
        self,
        *,
        repo: str = REPO,
        pr: int = PR,
        head_sha: str = HEAD,
        base_sha: str = BASE,
        base_ref: str = "main",
        live_tip: str | None = None,
        base_tip_rc: int = 0,
        pr_rc: int = 0,
        policy_text: str | None = None,
        policy_rc: int = 0,
        reviews: list[dict] | None = None,
        reviews_rc: int = 0,
    ) -> None:
        self.repo = repo
        self.pr = pr
        self.head_sha = head_sha
        self.base_sha = base_sha
        self.base_ref = base_ref
        self.live_tip = base_sha if live_tip is None else live_tip
        self.base_tip_rc = base_tip_rc
        self.pr_rc = pr_rc
        self.policy_text = policy_text
        self.policy_rc = policy_rc
        self.reviews = [_review()] if reviews is None else reviews
        self.reviews_rc = reviews_rc
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> tuple[int, str, str]:
        self.calls.append(list(args))
        if args[:2] == ["api", f"repos/{self.repo}/pulls/{self.pr}"]:
            if self.pr_rc:
                return self.pr_rc, "", "pr metadata unavailable"
            payload = {
                "head": {"sha": self.head_sha},
                "base": {"sha": self.base_sha, "ref": self.base_ref},
            }
            return 0, json.dumps(payload), ""
        if args[:2] == ["api", f"repos/{self.repo}/git/ref/heads/{self.base_ref}"]:
            if self.base_tip_rc:
                return self.base_tip_rc, "", "ref unavailable"
            return 0, self.live_tip + "\n", ""
        if args[:2] == ["api", f"repos/{self.repo}/contents/{GATE_PATH}"]:
            if self.policy_rc:
                return self.policy_rc, "", "policy unavailable"
            return 0, _policy_contents(self.policy_text), ""
        if args[:2] == ["api", f"repos/{self.repo}/pulls/{self.pr}/reviews"]:
            if self.reviews_rc:
                return self.reviews_rc, "", "reviews unavailable"
            return 0, json.dumps([self.reviews]), ""
        return 1, "", f"unexpected gh call: {args}"

    def policy_calls(self) -> list[list[str]]:
        return [call for call in self.calls if f"/contents/{GATE_PATH}" in " ".join(call)]


def _run_main(gh: FakeGh, argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with (
        mock.patch.object(MOD, "_run_gh", gh),
        contextlib.redirect_stdout(stdout),
        contextlib.redirect_stderr(stderr),
    ):
        rc = MOD.main(argv)
    return rc, stdout.getvalue(), stderr.getvalue()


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


def _local_evidence(**overrides: object) -> dict:
    evidence = {
        "schema_version": MOD.SCHEMA_VERSION,
        "repo": REPO,
        "ticket": 1088,
        "pr": PR,
        "head_sha": HEAD,
        "implementer_run_id": "impl-001",
        "reviewer_run_id": "rev-002",
        "state": "approved",
        "verdict": "확인됨",
        "acceptance_criteria": _valid_obs_payload()["acceptance_criteria"],
        "falsification_check": _valid_obs_payload()["falsification_check"],
        "code_notes": _valid_obs_payload()["code_notes"],
    }
    for key, value in overrides.items():
        evidence[key] = value
    return evidence


# Offline conformance projections of actual Gira decisions captured 2026-12-23.
# Each finish --dry-run --json source artifact exited 0. Projections retain only
# decision-bearing fields (blockers, review_evidence, policy, readiness outcome)
# and omit full CLI dumps (actions/checks/receipts/labels). Free-text receipt
# summaries are shortened; IDs, SHAs, review state, verdict, findings, and
# evidence_refs remain the observed values.
GIRA_CONFORMANCE_PROVENANCE = {
    "before1097": {
        "source": "../before1097.json",
        "sha256": "75a08bc2af26194ab05a5a1f67b3afeed96b488497f0e30a4e66f411543bf304",
        "command": "gira ticket finish 1097 --dry-run --json (exit 0)",
    },
    "after1097": {
        "source": "../after1097.json",
        "sha256": "dd56fbcad2c5040c0fcadcec948477d797bd54dc8485a51c63d62b4c0bd9927c",
        "command": "gira ticket finish 1097 --dry-run --json (exit 0)",
    },
    "before1088": {
        "source": "../before1088.json",
        "sha256": "0422aee5d9d011feb081caa8efc066a6c2d127579b08efc924f8f3d733009867",
        "command": "gira ticket finish 1088 --dry-run --json (exit 0)",
    },
    "live1098reviews": {
        "source": "../live1098reviews.json",
        "sha256": "5fd8cde7a8c7d9f982f74db07b02d4e9e9a17ff4cb7e4eaf9ce960bd3100f203",
        "command": "actual GitHub PR #1098 reviews; decoded receipt projections",
    },
}

_L_1098 = "497ed49909511a7e28b6e2f7dd85cfdd21fcdb87"
_B_1098 = "32a7e5a855bdb6adddf6de0b6f8cbe54edd531cf"
_HEAD_1089 = "c300aad1947f7e4e735870e5852f101652caa065"
_BASE_1089 = "c1ff42595c5ff005deb08b0628cc8e71f8d54c89"

GIRA_CONFORMANCE = {
    "before1097": {
        "repo": REPO,
        "issue": 1097,
        "pr": 1098,
        "blockers": ["recorded_review_blocked"],
        "review_policy": {
            "value": "required_or_recorded_independent",
            "allowed_recorders": ["StatPan"],
            "allowed_base_branches": ["main"],
        },
        "review_evidence": {
            "status": "blocked",
            "head_sha": _L_1098,
            "base_sha": _B_1098,
            "base_tip_sha": _B_1098,
            "blocker": "recorded_review_blocked",
        },
        "readiness": {
            "ready": False,
            "review_status": "blocked",
            "next_action": "address_review",
        },
    },
    "after1097": {
        "repo": REPO,
        "issue": 1097,
        "pr": 1098,
        "blockers": [],
        "review_policy": {
            "value": "required_or_recorded_independent",
            "allowed_recorders": ["StatPan"],
            "allowed_base_branches": ["main"],
        },
        "review_evidence": {
            "status": "independent_recorded",
            "head_sha": _L_1098,
            "base_sha": _B_1098,
            "base_tip_sha": _B_1098,
            "source": "recorded_independent_review",
            "recorder": "StatPan",
            "reviewer_id": "registry-independent-gate",
            "review_id": 6480468542,
        },
        "readiness": {
            "ready": True,
            "review_status": "independent_recorded",
            "next_action": "merge_when_policy_allows",
        },
    },
    "before1088": {
        "repo": REPO,
        "issue": 1088,
        "pr": 1089,
        "blockers": ["review_policy_stale_base"],
        "review_policy": {
            "value": "none",
            "source": f"base_commit:{_BASE_1089}:.gira/config.yaml",
        },
        "review_evidence": {
            "status": "blocked",
            "head_sha": _HEAD_1089,
            "base_sha": _BASE_1089,
            "base_tip_sha": _B_1098,
            "blocker": "review_policy_stale_base",
        },
        "readiness": {
            "ready": False,
            "review_status": "unknown",
            "review_policy_value": "not_evaluated",
            "next_action": "merge_when_policy_allows",
        },
    },
}

_REVIEW_1098_LINKS = [
    f"https://github.com/{REPO}/pull/1098",
    f"https://github.com/{REPO}/issues/1097#issuecomment-7994692834",
    f"https://github.com/{REPO}/pull/1098#issuecomment-7994639453",
    f"https://github.com/{REPO}/pull/1098#issuecomment-7995002423",
]

ACTUAL_1098_RECEIPTS = {
    "before_resolution": [
        {
            "review_id": 6480303499,
            "state": "COMMENTED",
            "commit_id": _L_1098,
            "login": "StatPan",
            "submitted_at": "2026-12-23T13:38:01Z",
            "receipt": {
                "schema_version": "gira-independent-review/v1",
                "repository": REPO,
                "pull_request": 1098,
                "head_sha": _L_1098,
                "base_ref": "main",
                "base_sha": _B_1098,
                "verdict": "BLOCKED",
                "reviewer": {
                    "id": "registry-independent-gate",
                    "kind": "ai",
                    "run_ref": "gira-run:registry-1097-independent-1223",
                },
                "implementer": {
                    "id": "registry-1097-author",
                    "kind": "ai",
                    "run_ref": f"git:{_L_1098}",
                },
                "recorder": "StatPan",
                "independent": True,
                "evidence_refs": [f"https://github.com/{REPO}/pull/1098"],
                "findings": [
                    {
                        "id": "review-result",
                        "severity": "blocking",
                        "status": "open",
                        "summary": "Independent review requested changes.",
                        "evidence_refs": [f"https://github.com/{REPO}/pull/1098"],
                    }
                ],
                "limitations": ["Live docs-only PR and fork execution not observed."],
            },
        }
    ],
    "after_resolution": [
        {
            "review_id": 6480303499,
            "state": "COMMENTED",
            "commit_id": _L_1098,
            "login": "StatPan",
            "submitted_at": "2026-12-23T13:38:01Z",
            "receipt": {
                "schema_version": "gira-independent-review/v1",
                "repository": REPO,
                "pull_request": 1098,
                "head_sha": _L_1098,
                "base_ref": "main",
                "base_sha": _B_1098,
                "verdict": "BLOCKED",
                "reviewer": {
                    "id": "registry-independent-gate",
                    "kind": "ai",
                    "run_ref": "gira-run:registry-1097-independent-1223",
                },
                "implementer": {
                    "id": "registry-1097-author",
                    "kind": "ai",
                    "run_ref": f"git:{_L_1098}",
                },
                "recorder": "StatPan",
                "independent": True,
                "evidence_refs": [f"https://github.com/{REPO}/pull/1098"],
                "findings": [
                    {
                        "id": "review-result",
                        "severity": "blocking",
                        "status": "open",
                        "summary": "Independent review requested changes.",
                        "evidence_refs": [f"https://github.com/{REPO}/pull/1098"],
                    }
                ],
                "limitations": ["Live docs-only PR and fork execution not observed."],
            },
        },
        {
            "review_id": 6480468542,
            "state": "COMMENTED",
            "commit_id": _L_1098,
            "login": "StatPan",
            "submitted_at": "2026-12-23T13:49:03Z",
            "receipt": {
                "schema_version": "gira-independent-review/v1",
                "repository": REPO,
                "pull_request": 1098,
                "head_sha": _L_1098,
                "base_ref": "main",
                "base_sha": _B_1098,
                "verdict": "GO",
                "reviewer": {
                    "id": "registry-independent-gate",
                    "kind": "ai",
                    "run_ref": "gira-run:registry-1097-contract-recheck",
                },
                "implementer": {
                    "id": "registry-1097-author",
                    "kind": "ai",
                    "run_ref": f"git:{_L_1098}",
                },
                "recorder": "StatPan",
                "independent": True,
                "evidence_refs": _REVIEW_1098_LINKS,
                "findings": [
                    {
                        "id": "review-result",
                        "severity": "blocking",
                        "status": "resolved",
                        "summary": "Resolved by reviewer run registry-1097-contract-recheck.",
                        "evidence_refs": _REVIEW_1098_LINKS,
                    }
                ],
                "limitations": ["Docs-only simulated locally, no live fork event."],
            },
        },
    ],
}

RUNTIME_TO_GIRA_BLOCKER = {
    "base_sha_stale": "review_policy_stale_base",
    "live_base_tip_unavailable": "review_evidence_unavailable",
    "review_policy_not_configured": "review_policy_not_configured",
    "review_policy_invalid": "review_policy_invalid",
    "review_changes_requested": "review_changes_requested",
    "recorded_review_blocked": "recorded_review_blocked",
    "recorded_review_invalid": "recorded_review_invalid",
    "recorded_review_stale": "recorded_review_stale",
    "review_required_but_absent": "review_required_but_absent",
}


def _parse_state_token(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for part in text.strip().split():
        key, separator, value = part.partition("=")
        if not separator:
            return {}
        fields[key] = value
    return fields


def _review_from_projection(projection: dict) -> dict:
    return _review(
        projection["review_id"],
        state=projection["state"],
        commit_id=projection["commit_id"],
        login=projection["login"],
        submitted_at=projection["submitted_at"],
        body=_receipt_body(projection["receipt"]),
    )


class LocalReviewerInvariantTests(unittest.TestCase):
    def test_parse_verdict_never_treats_missing_or_completed_as_approved(self) -> None:
        self.assertEqual(MOD.parse_verdict(""), ("unverifiable", "관측 불가"))
        self.assertEqual(MOD.parse_verdict("status: completed"), ("unverifiable", "관측 불가"))
        for bad in ("판정: 확인됨 아님", "판정: 확인됨\n판정: 확인 안 됨", "예시 판정: 확인됨"):
            self.assertEqual(MOD.parse_verdict(bad), ("unverifiable", "관측 불가"))
        self.assertEqual(MOD.parse_verdict("판정: 확인됨"), ("approved", "확인됨"))
        self.assertEqual(MOD.parse_verdict("판정: 확인 안 됨"), ("changes_requested", "확인 안 됨"))
        self.assertEqual(MOD.parse_verdict("판정: 관측 불가"), ("unverifiable", "관측 불가"))

    def test_verify_merge_enforces_structural_invariants(self) -> None:
        base = {
            "implementer_run_id": "impl-001",
            "reviewer_run_id": "rev-002",
            "head_sha": HEAD,
            "state": "approved",
            "verdict": "확인됨",
        }
        self.assertEqual(MOD.verify_merge_evidence(base, HEAD), [])
        self.assertTrue(any("equals" in f for f in MOD.verify_merge_evidence(dict(base, reviewer_run_id="impl-001"), HEAD)))
        self.assertTrue(any("head_sha mismatch" in f for f in MOD.verify_merge_evidence(base, OTHER_HEAD)))
        for bad_state in ("request_sent", "reviewing", "result_received", "changes_requested", "unverifiable", "completed"):
            self.assertTrue(MOD.verify_merge_evidence(dict(base, state=bad_state), HEAD), msg=f"{bad_state} must fail")

    def test_verify_merge_returns_exit_3_on_missing_or_unmet_observation_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = pathlib.Path(tmp) / "review.json"
            valid_obs = _valid_obs_payload()
            gh = FakeGh()

            cases = [
                _local_evidence(acceptance_criteria=[], falsification_check=valid_obs["falsification_check"]),
                _local_evidence(acceptance_criteria=[dict(valid_obs["acceptance_criteria"][0], command="")]),
                _local_evidence(acceptance_criteria=[dict(valid_obs["acceptance_criteria"][0], observed_output="")]),
                _local_evidence(acceptance_criteria=[dict(valid_obs["acceptance_criteria"][0], result="미충족")]),
                _local_evidence(
                    acceptance_criteria=[
                        dict(valid_obs["acceptance_criteria"][0], environment="substitute", scope_limit="")
                    ]
                ),
                _local_evidence(falsification_check=None),
            ]
            for evidence in cases:
                ev_path.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
                rc, _, _ = _run_main(gh, ["verify-merge", "--evidence", str(ev_path)])
                self.assertEqual(rc, 3, msg=json.dumps(evidence, ensure_ascii=False))

            ev_path.write_text(json.dumps(_local_evidence(), ensure_ascii=False), encoding="utf-8")
            rc, out, _ = _run_main(gh, ["verify-merge", "--evidence", str(ev_path)])
            self.assertEqual(rc, 0)
            self.assertIn("STATE=APPROVED", out)

    def test_verify_merge_requires_actual_gira_receipt_not_local_evidence_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = pathlib.Path(tmp) / "review.json"
            ev_path.write_text(json.dumps(_local_evidence(), ensure_ascii=False), encoding="utf-8")
            gh = FakeGh(reviews=[])
            rc, out, _ = _run_main(gh, ["verify-merge", "--evidence", str(ev_path)])
            self.assertEqual(rc, 1)
            self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=review_required_but_absent")

            native_only = FakeGh(
                reviews=[_review(state="APPROVED", body="native approval without Gira receipt")],
            )
            rc, out, _ = _run_main(native_only, ["verify-merge", "--evidence", str(ev_path)])
            self.assertEqual(rc, 1)
            self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=review_required_but_absent")

    def test_verify_merge_rejects_stale_base_even_on_nonpolicy_commit_before_policy_load(self) -> None:
        # The live base tip moved to a non-policy commit whose policy blobs are identical.
        # Unconditional pr.base.sha == live tip equality must still reject before policy load.
        gh = FakeGh(live_tip=OTHER_BASE)
        rc, out, _ = _run_main(gh, ["verify-merge", "--repo", REPO, "--pr", str(PR)])
        self.assertEqual(rc, 1)
        self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=base_sha_stale")
        self.assertEqual(gh.policy_calls(), [])
        self.assertEqual(len(gh.calls), 2)
        self.assertIn(f"repos/{REPO}/pulls/{PR}", " ".join(gh.calls[0]))
        self.assertIn(f"repos/{REPO}/git/ref/heads/main", " ".join(gh.calls[1]))

    def test_verify_merge_live_base_tip_unavailable_fails_closed(self) -> None:
        for gh in (
            FakeGh(base_tip_rc=1),
            FakeGh(live_tip="not-a-sha"),
            FakeGh(live_tip="abc123"),
        ):
            rc, out, _ = _run_main(gh, ["verify-merge", "--repo", REPO, "--pr", str(PR)])
            self.assertEqual(rc, 1)
            self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=live_base_tip_unavailable")
            self.assertEqual(gh.policy_calls(), [])

    def test_verify_merge_reads_policy_from_immutable_pr_base_and_fails_closed(self) -> None:
        gh = FakeGh(policy_rc=1)
        rc, out, _ = _run_main(gh, ["verify-merge", "--repo", REPO, "--pr", str(PR)])
        self.assertEqual(rc, 1)
        self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=review_policy_not_configured")
        self.assertEqual(len(gh.policy_calls()), 1)
        self.assertIn(f"ref={BASE}", " ".join(gh.policy_calls()[0]))

        invalid_policy = FakeGh(policy_text=json.dumps({"schema_version": "independent-review-gate/v1", "policy": "none"}))
        rc, out, _ = _run_main(invalid_policy, ["verify-merge", "--repo", REPO, "--pr", str(PR)])
        self.assertEqual(rc, 1)
        self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=review_policy_invalid")

        disallowed_branch = FakeGh(base_ref="release/3")
        rc, out, _ = _run_main(
            disallowed_branch,
            ["verify-merge", "--repo", REPO, "--pr", str(PR)],
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=base_branch_not_allowlisted")

    def test_verify_merge_rejects_caller_head_mismatch_against_remote_actual_head(self) -> None:
        gh = FakeGh(head_sha=OTHER_HEAD, reviews=[_review(commit_id=OTHER_HEAD, body=_receipt_body(_receipt(head_sha=OTHER_HEAD)))])
        rc, out, _ = _run_main(
            gh,
            ["verify-merge", "--repo", REPO, "--pr", str(PR), "--head-sha", HEAD],
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=head_mismatch")

        rc, out, _ = _run_main(
            gh,
            ["verify-merge", "--repo", REPO, "--pr", str(PR), "--head-sha", OTHER_HEAD],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            out.strip(),
            f"STATE=APPROVED review_id=501 recorder=StatPan reviewer_id=reviewer-run-1 head={OTHER_HEAD} base={BASE}",
        )

    def test_verify_merge_rejects_evidence_bound_to_old_head_even_with_live_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = pathlib.Path(tmp) / "review.json"
            ev_path.write_text(json.dumps(_local_evidence(head_sha=OTHER_HEAD), ensure_ascii=False), encoding="utf-8")
            gh = FakeGh()
            rc, out, _ = _run_main(gh, ["verify-merge", "--evidence", str(ev_path)])
            self.assertEqual(rc, 1)
            self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=head_mismatch")

    def test_verify_merge_accepts_valid_gira_receipt_without_alternate_merge(self) -> None:
        gh = FakeGh()
        rc, out, _ = _run_main(gh, ["verify-merge", "--repo", REPO, "--pr", str(PR)])
        self.assertEqual(rc, 0)
        self.assertEqual(
            out.strip(),
            f"STATE=APPROVED review_id=501 recorder=StatPan reviewer_id=reviewer-run-1 head={HEAD} base={BASE}",
        )
        self.assertNotIn("merge", " ".join(" ".join(call) for call in gh.calls))

    def test_verify_merge_blocks_on_blocked_receipt_and_active_changes_requested(self) -> None:
        blocked = _receipt(
            verdict="BLOCKED",
            findings=[
                {
                    "id": "finding-1",
                    "severity": "blocking",
                    "status": "open",
                    "summary": "Acceptance criterion not observed",
                }
            ],
        )
        gh = FakeGh(reviews=[_review(body=_receipt_body(blocked))])
        rc, out, _ = _run_main(gh, ["verify-merge", "--repo", REPO, "--pr", str(PR)])
        self.assertEqual(rc, 3)
        self.assertEqual(out.strip(), "STATE=CHANGES_REQUIRED reason=recorded_review_blocked")

        changes = FakeGh(
            reviews=[
                _review(review_id=601, state="CHANGES_REQUESTED", body="needs changes"),
            ]
        )
        rc, out, _ = _run_main(changes, ["verify-merge", "--repo", REPO, "--pr", str(PR)])
        self.assertEqual(rc, 3)
        self.assertEqual(out.strip(), "STATE=CHANGES_REQUIRED reason=review_changes_requested")

    def test_verify_merge_rejects_malformed_stale_or_non_gira_receipt_shapes(self) -> None:
        # Unknown key (not part of Gira's strict receipt struct) is malformed.
        extra = _receipt()
        extra["acceptance_checks"] = [{"criterion": "x"}]
        gh = FakeGh(reviews=[_review(body=_receipt_body(extra))])
        rc, out, _ = _run_main(gh, ["verify-merge", "--repo", REPO, "--pr", str(PR)])
        self.assertEqual(rc, 1)
        self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=recorded_review_invalid")

        # A receipt bound to an older head is stale, never approval for the live head.
        stale_receipt = _receipt(head_sha=OTHER_HEAD)
        gh = FakeGh(reviews=[_review(commit_id=OTHER_HEAD, body=_receipt_body(stale_receipt))])
        rc, out, _ = _run_main(gh, ["verify-merge", "--repo", REPO, "--pr", str(PR)])
        self.assertEqual(rc, 1)
        self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=recorded_review_stale")

        # Non-COMMENTED receipt is malformed.
        gh = FakeGh(reviews=[_review(state="APPROVED", body=_receipt_body())])
        rc, out, _ = _run_main(gh, ["verify-merge", "--repo", REPO, "--pr", str(PR)])
        self.assertEqual(rc, 1)
        self.assertEqual(out.strip(), "STATE=UNOBSERVABLE reason=recorded_review_invalid")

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
                        HEAD,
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
            evidence = json.loads(ev_path.read_text(encoding="utf-8"))
            self.assertEqual(evidence["state"], "changes_requested")
            self.assertEqual(evidence["verdict"], "확인 안 됨")
            gh = FakeGh()
            rc, _, _ = _run_main(gh, ["verify-merge", "--evidence", str(ev_path)])
            self.assertEqual(rc, 1)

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
            rc, _, _ = _run_main(gh, ["verify-merge", "--evidence", str(ev_path)])
            self.assertEqual(rc, 0)
            rc, _, _ = _run_main(
                gh,
                ["verify-merge", "--evidence", str(ev_path), "--head-sha", OTHER_HEAD],
            )
            self.assertEqual(rc, 1)

    def test_collect_cannot_reuse_observations_from_previous_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "review.json"
            path.write_text(json.dumps(_local_evidence()), encoding="utf-8")
            result = json.dumps({"result": "판정: 확인됨"})
            with (
                mock.patch.object(MOD, "_run_json", return_value=(0, {"manifest": {"status": "completed"}}, "")),
                mock.patch.object(MOD.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=result)),
            ):
                self.assertEqual(MOD.main(["collect", "--ticket", "1088", "--evidence", str(path)]), 0)
            current = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(current["state"], "changes_requested")
            self.assertNotIn("acceptance_criteria", current)
            self.assertNotIn("falsification_check", current)
            self.assertEqual(_run_main(FakeGh(), ["verify-merge", "--evidence", str(path)])[0], 1)

    def test_strict_v1_evidence_refs_and_no_self_review_receipts(self) -> None:
        violations = [
            ("empty evidence_refs", _receipt(evidence_refs=[])),
            ("non-https evidence_refs", _receipt(evidence_refs=["http://example.test/evidence"])),
            (
                "userinfo evidence_refs",
                _receipt(evidence_refs=["https://user:pass@example.test/evidence"]),
            ),
            (
                "resolved finding missing evidence_refs",
                _receipt(
                    verdict="GO",
                    findings=[
                        {
                            "id": "review-result",
                            "severity": "blocking",
                            "status": "resolved",
                            "summary": "resolved",
                        }
                    ],
                ),
            ),
            (
                "self reviewer id",
                _receipt(
                    reviewer={"id": "implementer-run-1", "kind": "ai", "run_ref": "gira-run:rev-1"}
                ),
            ),
            (
                "self reviewer run_ref",
                _receipt(
                    implementer={"id": "implementer-run-1", "kind": "ai", "run_ref": "gira-run:rev-1"}
                ),
            ),
            ("independent false", _receipt(independent=False)),
        ]
        for label, receipt in violations:
            with self.subTest(label=label):
                gh = FakeGh(reviews=[_review(body=_receipt_body(receipt))])
                rc, out, _ = _run_main(gh, ["verify-merge", "--repo", REPO, "--pr", str(PR)])
                self.assertEqual(rc, 1)
                self.assertEqual(
                    _parse_state_token(out),
                    {"STATE": "UNOBSERVABLE", "reason": "recorded_review_invalid"},
                )


class GiraOfflineConformanceTests(unittest.TestCase):
    def test_conformance_projections_have_provenance_and_stay_compact(self) -> None:
        self.assertEqual(
            set(GIRA_CONFORMANCE_PROVENANCE),
            {"before1097", "after1097", "before1088", "live1098reviews"},
        )
        for name in ("before1097", "after1097", "before1088"):
            provenance = GIRA_CONFORMANCE_PROVENANCE[name]
            self.assertTrue(provenance["source"].startswith("../"))
            self.assertRegex(provenance["sha256"], r"^[0-9a-f]{64}$")
            self.assertIn("--dry-run --json (exit 0)", provenance["command"])
            self.assertLess(len(json.dumps(GIRA_CONFORMANCE[name], ensure_ascii=False)), 2048)
        live_provenance = GIRA_CONFORMANCE_PROVENANCE["live1098reviews"]
        self.assertEqual(live_provenance["source"], "../live1098reviews.json")
        self.assertRegex(live_provenance["sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(
            [item["review_id"] for item in ACTUAL_1098_RECEIPTS["before_resolution"]],
            [6480303499],
        )
        self.assertEqual(
            [item["review_id"] for item in ACTUAL_1098_RECEIPTS["after_resolution"]],
            [6480303499, 6480468542],
        )
        self.assertLess(len(json.dumps(ACTUAL_1098_RECEIPTS, ensure_ascii=False)), 8192)

    def test_before1088_stale_base_even_none_policy_matches_official_blocker(self) -> None:
        fixture = GIRA_CONFORMANCE["before1088"]
        evidence = fixture["review_evidence"]
        self.assertEqual(fixture["blockers"], ["review_policy_stale_base"])
        self.assertEqual(fixture["review_policy"]["value"], "none")
        self.assertEqual(fixture["readiness"]["review_policy_value"], "not_evaluated")
        self.assertEqual(evidence["base_sha"], _BASE_1089)
        self.assertEqual(evidence["base_tip_sha"], _B_1098)
        self.assertNotEqual(evidence["base_sha"], evidence["base_tip_sha"])

        gh = FakeGh(
            repo=fixture["repo"],
            pr=fixture["pr"],
            head_sha=evidence["head_sha"],
            base_sha=evidence["base_sha"],
            base_ref="main",
            live_tip=evidence["base_tip_sha"],
        )
        rc, out, _ = _run_main(
            gh,
            ["verify-merge", "--repo", fixture["repo"], "--pr", str(fixture["pr"])],
        )
        token = _parse_state_token(out)
        self.assertEqual(rc, 1)
        self.assertEqual(token, {"STATE": "UNOBSERVABLE", "reason": "base_sha_stale"})
        self.assertEqual(RUNTIME_TO_GIRA_BLOCKER[token["reason"]], fixture["blockers"][0])
        self.assertEqual(gh.policy_calls(), [])
        self.assertIn("git/ref/heads/main", " ".join(gh.calls[1]))

    def test_before1097_blocked_receipt_matches_recorded_review_blocked(self) -> None:
        fixture = GIRA_CONFORMANCE["before1097"]
        evidence = fixture["review_evidence"]
        self.assertEqual(fixture["blockers"], ["recorded_review_blocked"])
        self.assertEqual(evidence["status"], "blocked")
        self.assertEqual(evidence["base_sha"], evidence["base_tip_sha"])
        reviews = [
            _review_from_projection(item)
            for item in ACTUAL_1098_RECEIPTS["before_resolution"]
        ]
        gh = FakeGh(
            repo=fixture["repo"],
            pr=fixture["pr"],
            head_sha=evidence["head_sha"],
            base_sha=evidence["base_sha"],
            live_tip=evidence["base_tip_sha"],
            reviews=reviews,
        )
        rc, out, _ = _run_main(
            gh,
            ["verify-merge", "--repo", fixture["repo"], "--pr", str(fixture["pr"])],
        )
        token = _parse_state_token(out)
        self.assertEqual(rc, 3)
        self.assertEqual(token, {"STATE": "CHANGES_REQUIRED", "reason": "recorded_review_blocked"})
        self.assertEqual(RUNTIME_TO_GIRA_BLOCKER[token["reason"]], fixture["blockers"][0])

    def test_after1097_resolved_receipt_matches_independent_recorded_fields(self) -> None:
        fixture = GIRA_CONFORMANCE["after1097"]
        evidence = fixture["review_evidence"]
        self.assertEqual(fixture["blockers"], [])
        self.assertEqual(evidence["status"], "independent_recorded")
        self.assertEqual(evidence["source"], "recorded_independent_review")
        self.assertEqual(evidence["base_sha"], evidence["base_tip_sha"])
        self.assertEqual(fixture["readiness"]["review_status"], "independent_recorded")
        reviews = [
            _review_from_projection(item)
            for item in ACTUAL_1098_RECEIPTS["after_resolution"]
        ]
        gh = FakeGh(
            repo=fixture["repo"],
            pr=fixture["pr"],
            head_sha=evidence["head_sha"],
            base_sha=evidence["base_sha"],
            live_tip=evidence["base_tip_sha"],
            reviews=reviews,
        )
        rc, out, _ = _run_main(
            gh,
            ["verify-merge", "--repo", fixture["repo"], "--pr", str(fixture["pr"])],
        )
        token = _parse_state_token(out)
        self.assertEqual(rc, 0)
        self.assertEqual(
            token,
            {
                "STATE": "APPROVED",
                "review_id": str(evidence["review_id"]),
                "recorder": evidence["recorder"],
                "reviewer_id": evidence["reviewer_id"],
                "head": evidence["head_sha"],
                "base": evidence["base_sha"],
            },
        )

    def test_contract_reason_mapping_is_explicit(self) -> None:
        self.assertEqual(RUNTIME_TO_GIRA_BLOCKER["base_sha_stale"], "review_policy_stale_base")
        self.assertEqual(
            RUNTIME_TO_GIRA_BLOCKER["live_base_tip_unavailable"],
            "review_evidence_unavailable",
        )
        for contract_reason in (
            "review_policy_not_configured",
            "review_policy_invalid",
            "review_changes_requested",
            "recorded_review_blocked",
            "recorded_review_invalid",
            "recorded_review_stale",
            "review_required_but_absent",
        ):
            self.assertEqual(RUNTIME_TO_GIRA_BLOCKER[contract_reason], contract_reason)


if __name__ == "__main__":
    unittest.main()
