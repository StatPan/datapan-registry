#!/usr/bin/env python3
"""Repo-local independent reviewer wrapper using `gira run` (Option 가).

Enforces all four review invariants as code:
1. Reviewer executes in a separate `gira run` process (`implementer_run_id != reviewer_run_id`).
2. Tracks six distinct lifecycle states:
   `request_sent`, `reviewing`, `result_received`, `changes_requested`, `unverifiable`, `approved`.
   `completed` is never treated as `approved`.
3. Evidence is bound to the exact `head_sha` and re-verified right before merge (`verify-merge`).
4. Missing, empty, or unparseable reviewer output maps to `unverifiable` (`관측 불가`), never pass.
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
VALID_STATES = (
    "request_sent",
    "reviewing",
    "result_received",
    "changes_requested",
    "unverifiable",
    "approved",
)
VERDICT_PATTERN = re.compile(r"판정\s*[:：]\s*(확인됨|확인 안 됨|관측 불가)")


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


def verify_merge_evidence(evidence: dict[str, Any], current_head_sha: str) -> list[str]:
    """Return a list of blocking violations; empty list means merge gate passes."""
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
        f"PR #{args.pr} head={head_sha} independent review. "
        "마지막 줄에 반드시 `판정: 확인됨`, `판정: 확인 안 됨`, 또는 `판정: 관측 불가` 중 하나만 기록하십시오."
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

    state, verdict = parse_verdict(result_text)
    evidence["state"] = state
    evidence["verdict"] = verdict
    evidence["collected_at"] = _utc_now()
    _write_evidence(args.evidence, evidence)
    print(json.dumps(evidence, ensure_ascii=False))
    return 0


def cmd_verify_merge(args: argparse.Namespace) -> int:
    if not args.evidence.is_file():
        print(f"FAIL review-gate: missing evidence file: {args.evidence}", file=sys.stderr)
        return 1
    try:
        evidence = _read_evidence(args.evidence)
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL review-gate: unreadable evidence file: {exc}", file=sys.stderr)
        return 1
    failures = verify_merge_evidence(evidence, args.head_sha)
    out = {
        "status": "ok" if not failures else "fail",
        "state": evidence.get("state"),
        "verdict": evidence.get("verdict"),
        "head_sha": evidence.get("head_sha"),
        "current_head_sha": args.head_sha,
        "implementer_run_id": evidence.get("implementer_run_id"),
        "reviewer_run_id": evidence.get("reviewer_run_id"),
        "failures": failures,
    }
    print(json.dumps(out, ensure_ascii=False))
    if failures:
        for msg in failures:
            print(f"FAIL review-gate: {msg}", file=sys.stderr)
        return 1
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

    p_verify = sub.add_parser("verify-merge", help="Re-verify head-bound approval evidence before merging")
    p_verify.add_argument("--evidence", type=pathlib.Path, required=True)
    p_verify.add_argument("--head-sha", required=True)
    p_verify.set_defaults(func=cmd_verify_merge)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
