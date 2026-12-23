#!/usr/bin/env python3
"""Repo-local independent reviewer wrapper using `gira run` (Option 가).

Enforces observation-based GO receipt invariants as code:
1. Reviewer executes in a separate `gira run` process (`implementer_run_id != reviewer_run_id`).
2. Tracks six distinct lifecycle states:
   `request_sent`, `reviewing`, `result_received`, `changes_requested`, `unverifiable`, `approved`.
   `completed` is never treated as `approved`.
3. Evidence is bound to the exact `head_sha` and re-verified right before merge (`verify-merge`).
4. Missing, empty, or unparseable reviewer output maps to `unverifiable` (`관측 불가`), never pass.
5. GO requires real observation evidence per acceptance criterion (`command`, `observed_output`,
   `충족`/`미충족`, `real`/`substitute` + `scope_limit` when substitute) plus `falsification_check`.
   Code notes (`code_notes`) are never accepted as pass evidence. Any missing or unmet criterion
   fails `verify-merge` with exit code `3` (`확인 안 됨`).
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys
from datetime import UTC, datetime
from typing import Any

SCHEMA_VERSION = "datapan.local-review-evidence.v1"
EXIT_STRUCTURAL_FAIL = 1
EXIT_UNMET_EVIDENCE = 3
VALID_STATES = (
    "request_sent",
    "reviewing",
    "result_received",
    "changes_requested",
    "unverifiable",
    "approved",
)
VALID_CRITERION_RESULTS = ("충족", "미충족")
VALID_ENVIRONMENTS = ("real", "substitute")
VERDICT_PATTERN = re.compile(r"판정\s*[:：]\s*(확인됨|확인 안 됨|관측 불가)")
JSON_BLOCK_PATTERN = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _run_json(cmd: list[str]) -> tuple[int, dict[str, Any], str]:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        return proc.returncode, {}, (proc.stderr or proc.stdout).strip()
    raw = proc.stdout.strip()
    if not raw:
        return 1, {}, "empty JSON output"
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return 1, {}, f"invalid JSON output: {exc}"
    if not isinstance(payload, dict):
        return 1, {}, "expected JSON object"
    return 0, payload, ""


def _write_evidence(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _read_evidence(path: pathlib.Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def parse_verdict(text: str | None) -> tuple[str, str]:
    """Map raw reviewer output strictly to (state, verdict). Never treats `completed` as approved."""
    body = str(text or "").strip()
    if not body:
        return "unverifiable", "관측 불가"
    match = VERDICT_PATTERN.search(body)
    if not match:
        return "unverifiable", "관측 불가"
    verdict = match.group(1)
    if verdict == "확인됨":
        return "approved", "확인됨"
    if verdict == "확인 안 됨":
        return "changes_requested", "확인 안 됨"
    return "unverifiable", "관측 불가"


def extract_observation_payload(text: str | None) -> dict[str, Any]:
    """Extract optional fenced JSON evidence block from reviewer text."""
    body = str(text or "")
    for match in JSON_BLOCK_PATTERN.finditer(body):
        try:
            parsed = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and (
            "acceptance_criteria" in parsed or "falsification_check" in parsed or "code_notes" in parsed
        ):
            return parsed
    return {}


def validate_acceptance_evidence(evidence: dict[str, Any]) -> list[str]:
    """Require complete observation evidence per criterion plus falsification check.

    `code_notes` are intentionally ignored for pass/fail gating.
    """
    failures: list[str] = []
    criteria = evidence.get("acceptance_criteria")
    if not isinstance(criteria, list) or len(criteria) == 0:
        failures.append("missing or empty acceptance_criteria evidence")
    else:
        for idx, item in enumerate(criteria, start=1):
            if not isinstance(item, dict):
                failures.append(f"acceptance_criteria[{idx}] must be an object")
                continue
            label = str(item.get("criterion") or "").strip()
            command = str(item.get("command") or "").strip()
            observed = str(item.get("observed_output") or "").strip()
            result = str(item.get("result") or "").strip()
            env = str(item.get("environment") or "").strip()
            scope_limit = str(item.get("scope_limit") or "").strip()
            if not label:
                failures.append(f"acceptance_criteria[{idx}] missing criterion")
            if not command:
                failures.append(f"acceptance_criteria[{idx}] missing command")
            if not observed:
                failures.append(f"acceptance_criteria[{idx}] missing observed_output")
            if result not in VALID_CRITERION_RESULTS:
                failures.append(f"acceptance_criteria[{idx}] invalid result: {result!r}")
            elif result == "미충족":
                failures.append(f"acceptance_criteria[{idx}] not met (미충족): {label or idx}")
            if env not in VALID_ENVIRONMENTS:
                failures.append(f"acceptance_criteria[{idx}] invalid environment: {env!r}")
            elif env == "substitute" and not scope_limit:
                failures.append(f"acceptance_criteria[{idx}] substitute environment requires scope_limit")

    falsification = evidence.get("falsification_check")
    if not isinstance(falsification, dict):
        failures.append("missing falsification_check")
    else:
        if not str(falsification.get("if_wrong_signal") or "").strip():
            failures.append("falsification_check missing if_wrong_signal")
        if not str(falsification.get("observed") or "").strip():
            failures.append("falsification_check missing observed")

    return failures


def verify_merge_evidence(evidence: dict[str, Any], current_head_sha: str) -> list[str]:
    """Return structural/head/state blocking violations; empty list means structural checks pass."""
    failures: list[str] = []
    impl_id = str(evidence.get("implementer_run_id") or "").strip()
    rev_id = str(evidence.get("reviewer_run_id") or "").strip()
    if not impl_id:
        failures.append("missing implementer_run_id")
    if not rev_id:
        failures.append("missing reviewer_run_id")
    if impl_id and rev_id and impl_id == rev_id:
        failures.append(f"implementer_run_id equals reviewer_run_id ({impl_id})")

    state = str(evidence.get("state") or "").strip()
    verdict = str(evidence.get("verdict") or "").strip()
    if state == "completed":
        failures.append("state 'completed' is not an approval")
    elif state not in VALID_STATES:
        failures.append(f"invalid state: {state!r}")
    elif state != "approved":
        failures.append(f"state is {state!r}, not 'approved'")

    if verdict != "확인됨":
        failures.append(f"verdict is {verdict!r}, not '확인됨'")

    recorded_head = str(evidence.get("head_sha") or "").strip()
    expected_head = str(current_head_sha or "").strip()
    if not recorded_head or not expected_head:
        failures.append("missing head_sha binding")
    elif recorded_head != expected_head:
        failures.append(f"head_sha mismatch: evidence={recorded_head} current={expected_head}")

    return failures


def cmd_start(args: argparse.Namespace) -> int:
    impl_id = str(args.implementer_run_id or "").strip()
    head_sha = str(args.head_sha or "").strip()
    if not impl_id or not head_sha:
        print("ERROR: --implementer-run-id and --head-sha are required", file=sys.stderr)
        return 2

    context = (
        f"PR #{args.pr} head={head_sha} independent observation-based review. "
        "코드 리뷰 소견만으로는 통과시킬 수 없습니다. "
        "반드시 ```json 블록으로 acceptance_criteria(각 항목: criterion, command, observed_output, "
        "result='충족'|'미충족', environment='real'|'substitute', substitute인 경우 scope_limit), "
        "falsification_check(if_wrong_signal, observed), 선택적 code_notes(통과 근거 아님)를 남기고 "
        "마지막 줄에 `판정: 확인됨`, `판정: 확인 안 됨`, 또는 `판정: 관측 불가` 중 하나만 기록하십시오."
    )
    gira_cmd = [
        "gira",
        "run",
        "start",
        str(args.ticket),
        "--repo",
        args.repo,
        "--role",
        "reviewer",
        "--context",
        context,
        "--json",
    ]
    if args.dry_run:
        gira_cmd.append("--dry-run")
    else:
        gira_cmd.extend(["--apply", "--exec"])

    rc, payload, err = _run_json(gira_cmd)
    if rc != 0:
        print(f"ERROR: gira run start failed (exit {rc}): {err}", file=sys.stderr)
        return rc

    manifest = payload.get("manifest") if isinstance(payload.get("manifest"), dict) else {}
    reviewer_run_id = str(manifest.get("run_id") or payload.get("run_id") or "").strip()
    if not reviewer_run_id:
        print("ERROR: gira run start did not return manifest.run_id", file=sys.stderr)
        return 1
    if reviewer_run_id == impl_id:
        print(f"ERROR: reviewer_run_id matches implementer_run_id ({impl_id})", file=sys.stderr)
        return 1

    evidence = {
        "schema_version": SCHEMA_VERSION,
        "repo": args.repo,
        "ticket": int(args.ticket),
        "pr": int(args.pr),
        "head_sha": head_sha,
        "implementer_run_id": impl_id,
        "reviewer_run_id": reviewer_run_id,
        "executor": str(manifest.get("executor") or "codex"),
        "manifest_path": str(manifest.get("manifest_path") or ""),
        "result_path": str(manifest.get("result_path") or ""),
        "state": "request_sent",
        "verdict": None,
        "raw_runner_status": str(manifest.get("status") or ""),
        "acceptance_criteria": [],
        "falsification_check": None,
        "code_notes": [],
        "dry_run": bool(args.dry_run),
        "requested_at": _utc_now(),
        "collected_at": None,
    }
    _write_evidence(args.evidence, evidence)
    print(json.dumps(evidence, ensure_ascii=False))
    return 0


def cmd_collect(args: argparse.Namespace) -> int:
    evidence = _read_evidence(args.evidence)
    reviewer_run_id = str(evidence.get("reviewer_run_id") or "").strip()
    if not reviewer_run_id:
        print("ERROR: evidence missing reviewer_run_id", file=sys.stderr)
        return 1

    status_rc, status_payload, status_err = _run_json(
        ["gira", "run", "status", "--id", reviewer_run_id, "--ticket", str(args.ticket), "--repo", args.repo, "--json"]
    )
    if status_rc != 0:
        evidence["state"] = "unverifiable"
        evidence["verdict"] = "관측 불가"
        evidence["error"] = f"status failed (exit {status_rc}): {status_err}"
        evidence["collected_at"] = _utc_now()
        _write_evidence(args.evidence, evidence)
        print(json.dumps(evidence, ensure_ascii=False))
        return 1

    manifest = status_payload.get("manifest") if isinstance(status_payload.get("manifest"), dict) else status_payload
    raw_status = str(manifest.get("status") or "").strip().lower()
    evidence["raw_runner_status"] = raw_status

    if raw_status in {"running", "started", "queued", "pending", "in_progress"}:
        evidence["state"] = "reviewing"
        evidence["verdict"] = None
        evidence["collected_at"] = _utc_now()
        _write_evidence(args.evidence, evidence)
        print(json.dumps(evidence, ensure_ascii=False))
        return 0

    # Runner stopped/completed — explicitly read output; NEVER equate completed with approved.
    evidence["state"] = "result_received"
    collect_proc = subprocess.run(
        ["gira", "run", "collect", "--id", reviewer_run_id, "--ticket", str(args.ticket), "--repo", args.repo, "--json"],
        capture_output=True,
        text=True,
    )
    if collect_proc.returncode != 0:
        evidence["state"] = "unverifiable"
        evidence["verdict"] = "관측 불가"
        evidence["error"] = (collect_proc.stderr or collect_proc.stdout).strip()
        evidence["collected_at"] = _utc_now()
        _write_evidence(args.evidence, evidence)
        print(json.dumps(evidence, ensure_ascii=False))
        return 1

    raw_text = collect_proc.stdout.strip()
    try:
        parsed_collect = json.loads(raw_text)
        if isinstance(parsed_collect, dict):
            result_text = str(
                parsed_collect.get("result")
                or parsed_collect.get("content")
                or parsed_collect.get("output")
                or ""
            )
        else:
            result_text = raw_text
    except json.JSONDecodeError:
        result_text = raw_text

    obs = extract_observation_payload(result_text)
    if "acceptance_criteria" in obs:
        evidence["acceptance_criteria"] = obs["acceptance_criteria"]
    if "falsification_check" in obs:
        evidence["falsification_check"] = obs["falsification_check"]
    if "code_notes" in obs:
        evidence["code_notes"] = obs["code_notes"]

    state, verdict = parse_verdict(result_text)
    if verdict == "확인됨":
        obs_failures = validate_acceptance_evidence(evidence)
        if obs_failures:
            state = "changes_requested"
            verdict = "확인 안 됨"
            evidence["evidence_failures"] = obs_failures
        else:
            evidence.pop("evidence_failures", None)

    evidence["state"] = state
    evidence["verdict"] = verdict
    evidence["collected_at"] = _utc_now()
    _write_evidence(args.evidence, evidence)
    print(json.dumps(evidence, ensure_ascii=False))
    return 0


def cmd_verify_merge(args: argparse.Namespace) -> int:
    if not args.evidence.is_file():
        print(f"FAIL review-gate: missing evidence file: {args.evidence}", file=sys.stderr)
        return EXIT_STRUCTURAL_FAIL
    try:
        evidence = _read_evidence(args.evidence)
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL review-gate: unreadable evidence file: {exc}", file=sys.stderr)
        return EXIT_STRUCTURAL_FAIL

    structural_failures = verify_merge_evidence(evidence, args.head_sha)
    if structural_failures:
        out = {
            "status": "fail",
            "state": evidence.get("state"),
            "verdict": evidence.get("verdict"),
            "head_sha": evidence.get("head_sha"),
            "current_head_sha": args.head_sha,
            "implementer_run_id": evidence.get("implementer_run_id"),
            "reviewer_run_id": evidence.get("reviewer_run_id"),
            "failures": structural_failures,
        }
        print(json.dumps(out, ensure_ascii=False))
        for msg in structural_failures:
            print(f"FAIL review-gate: {msg}", file=sys.stderr)
        return EXIT_STRUCTURAL_FAIL

    obs_failures = validate_acceptance_evidence(evidence)
    if obs_failures:
        out = {
            "status": "fail",
            "state": "changes_requested",
            "verdict": "확인 안 됨",
            "head_sha": evidence.get("head_sha"),
            "current_head_sha": args.head_sha,
            "implementer_run_id": evidence.get("implementer_run_id"),
            "reviewer_run_id": evidence.get("reviewer_run_id"),
            "failures": obs_failures,
        }
        print(json.dumps(out, ensure_ascii=False))
        for msg in obs_failures:
            print(f"FAIL observation-gate: {msg}", file=sys.stderr)
        return EXIT_UNMET_EVIDENCE

    out = {
        "status": "ok",
        "state": evidence.get("state"),
        "verdict": evidence.get("verdict"),
        "head_sha": evidence.get("head_sha"),
        "current_head_sha": args.head_sha,
        "implementer_run_id": evidence.get("implementer_run_id"),
        "reviewer_run_id": evidence.get("reviewer_run_id"),
        "failures": [],
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Launch an independent reviewer run via gira run start")
    p_start.add_argument("--ticket", type=int, required=True)
    p_start.add_argument("--pr", type=int, required=True)
    p_start.add_argument("--head-sha", required=True)
    p_start.add_argument("--implementer-run-id", required=True)
    p_start.add_argument("--evidence", type=pathlib.Path, required=True)
    p_start.add_argument("--repo", default="StatPan/datapan-registry")
    p_start.add_argument("--dry-run", action="store_true")
    p_start.set_defaults(func=cmd_start)

    p_collect = sub.add_parser("collect", help="Collect reviewer status/output into distinct lifecycle states")
    p_collect.add_argument("--ticket", type=int, required=True)
    p_collect.add_argument("--evidence", type=pathlib.Path, required=True)
    p_collect.add_argument("--repo", default="StatPan/datapan-registry")
    p_collect.set_defaults(func=cmd_collect)

    p_verify = sub.add_parser("verify-merge", help="Re-verify head-bound approval and observation evidence before merging")
    p_verify.add_argument("--evidence", type=pathlib.Path, required=True)
    p_verify.add_argument("--head-sha", required=True)
    p_verify.set_defaults(func=cmd_verify_merge)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
