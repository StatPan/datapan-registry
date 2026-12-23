#!/usr/bin/env python3
"""Repo-local independent reviewer wrapper using `gira run` (Option 가).

Enforces observation-based GO receipt invariants as code:
1. Reviewer executes in a separate `gira run` process (`implementer_run_id != reviewer_run_id`).
2. Tracks six distinct lifecycle states:
   `request_sent`, `reviewing`, `result_received`, `changes_requested`, `unverifiable`, `approved`.
   `completed` is never treated as `approved`.
3. `verify-merge` is always a live verification against GitHub:
   - It reads the actual remote PR head/base/base_ref with `gh api`, never trusting a caller SHA.
   - It verifies the live base branch tip equals `pr.base.sha` unconditionally BEFORE loading
     any policy (`STATE=UNOBSERVABLE reason=live_base_tip_unavailable|base_sha_stale`, exit 1).
     This catches non-policy commits on the base branch as well as policy drift.
   - Only after that does it read `config/independent-review-gate.v1.json` at the immutable
     PR base commit and require the `required_or_recorded_independent` gate to be valid.
   - It enforces an actual `gira:independent-review/v1` COMMENTED PR review receipt bound to
     the live head/base/base_ref (mirroring `gira`'s `finish_review_policy.go`). Local
     evidence JSON alone is never approval.
4. Local evidence (`start`/`collect`) remains supported and is additionally validated when
   `--evidence` is supplied; missing, empty, or unparseable reviewer output maps to
   `unverifiable` (`관측 불가`), never pass.
5. GO requires real observation evidence per acceptance criterion (`command`, `observed_output`,
   `충족`/`미충족`, `real`/`substitute` + `scope_limit` when substitute) plus `falsification_check`.
   Code notes (`code_notes`) are never accepted as pass evidence. Any missing or unmet criterion
   fails `verify-merge` with exit code `3` (`확인 안 됨`).
6. This script never merges and is not an alternate merge path. The merge gate is `gira`
   (`gira ticket finish`), which re-verifies the committed base policy and recorded receipt.
"""

from __future__ import annotations

import argparse
import base64
import json
import pathlib
import re
import subprocess
import sys
import urllib.parse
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

DEFAULT_REPO = "StatPan/datapan-registry"
INDEPENDENT_REVIEW_MARKER = "<!-- gira:independent-review/v1 -->"
INDEPENDENT_REVIEW_SCHEMA = "gira-independent-review/v1"
RECORDED_REVIEW_GATE_PATH = "config/independent-review-gate.v1.json"
RECORDED_REVIEW_GATE_SCHEMA = "independent-review-gate/v1"
RECORDED_REVIEW_POLICY = "required_or_recorded_independent"
HEX40_PATTERN = re.compile(r"^[0-9a-fA-F]{40}$")
REPO_PATTERN = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
GH_LOGIN_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?(?:\[bot\])?$")
BRANCH_PATTERN = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
RECEIPT_KEYS = frozenset(
    {
        "schema_version",
        "repository",
        "pull_request",
        "head_sha",
        "base_ref",
        "base_sha",
        "verdict",
        "reviewer",
        "implementer",
        "recorder",
        "independent",
        "evidence_refs",
        "findings",
        "supersedes_review_ids",
        "limitations",
    }
)
IDENTITY_KEYS = frozenset({"id", "kind", "run_ref"})
FINDING_KEYS = frozenset({"id", "severity", "status", "summary", "evidence_refs"})
GATE_KEYS = frozenset({"schema_version", "policy", "allowed_recorders", "allowed_base_branches"})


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
    match = VERDICT_PATTERN.fullmatch(body.splitlines()[-1].strip())
    if not match or len(VERDICT_PATTERN.findall(body)) != 1:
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


def _print_state(state: str, reason: str | None = None, **fields: Any) -> None:
    parts = [f"STATE={state}"]
    if reason:
        parts.append(f"reason={reason}")
    for key, value in fields.items():
        if value is None:
            continue
        text = str(value).strip()
        if text:
            parts.append(f"{key}={text}")
    print(" ".join(parts))


def _normalize_hex40(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not HEX40_PATTERN.fullmatch(text):
        return ""
    return text.lower()


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    seen: set[str] = set()
    for key, value in pairs:
        if not isinstance(key, str) or any(ord(ch) > 127 for ch in key):
            raise ValueError("non-ASCII JSON key")
        folded = key.lower()
        if folded in seen:
            raise ValueError(f"duplicate JSON key: {key}")
        seen.add(folded)
        result[key] = value
    return result


def _strict_json_loads(raw: str) -> Any:
    decoder = json.JSONDecoder(object_pairs_hook=_unique_json_object)
    obj, end = decoder.raw_decode(raw.strip())
    if raw.strip()[end:].strip():
        raise ValueError("trailing JSON")
    return obj


def _run_gh(args: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", "gh command timed out"
    return proc.returncode, proc.stdout, proc.stderr


def _valid_branch_ref(value: Any) -> bool:
    return isinstance(value, str) and bool(BRANCH_PATTERN.fullmatch(value.strip())) and ".." not in value


def _gh_pr_metadata(repo: str, pr: int) -> dict[str, str] | None:
    rc, out, _ = _run_gh(["api", f"repos/{repo}/pulls/{pr}"])
    if rc != 0:
        return None
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    head = payload.get("head")
    base = payload.get("base")
    if not isinstance(head, dict) or not isinstance(base, dict):
        return None
    head_sha = _normalize_hex40(head.get("sha"))
    base_sha = _normalize_hex40(base.get("sha"))
    base_ref = base.get("ref")
    if not head_sha or not base_sha or not _valid_branch_ref(base_ref):
        return None
    return {"head_sha": head_sha, "base_sha": base_sha, "base_ref": str(base_ref).strip()}


def _gh_live_base_tip(repo: str, base_ref: str) -> str:
    rc, out, _ = _run_gh(
        ["api", f"repos/{repo}/git/ref/heads/{base_ref}", "--jq", ".object.sha"]
    )
    if rc != 0:
        return ""
    return _normalize_hex40(out)


def _gh_base_policy_text(repo: str, base_sha: str) -> tuple[str | None, str | None]:
    rc, out, _ = _run_gh(
        [
            "api",
            f"repos/{repo}/contents/{RECORDED_REVIEW_GATE_PATH}",
            "--method",
            "GET",
            "-f",
            f"ref={base_sha}",
        ]
    )
    if rc != 0:
        return None, "review_policy_not_configured"
    try:
        meta = json.loads(out)
    except json.JSONDecodeError:
        return None, "review_policy_invalid"
    if not isinstance(meta, dict):
        return None, "review_policy_invalid"
    if (
        meta.get("type") != "file"
        or meta.get("path") != RECORDED_REVIEW_GATE_PATH
        or meta.get("encoding") != "base64"
    ):
        return None, "review_policy_invalid"
    encoded = meta.get("content")
    if not isinstance(encoded, str) or not encoded.strip():
        return None, "review_policy_invalid"
    try:
        return base64.b64decode("".join(encoded.split())).decode("utf-8"), None
    except Exception:  # noqa: BLE001
        return None, "review_policy_invalid"


def _validate_review_gate_policy(
    raw: str, base_ref: str
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        policy = _strict_json_loads(raw)
    except Exception:  # noqa: BLE001
        return None, "review_policy_invalid"
    if not isinstance(policy, dict) or set(policy) - GATE_KEYS:
        return None, "review_policy_invalid"
    schema_version = policy.get("schema_version")
    if not isinstance(schema_version, str) or schema_version.strip() != RECORDED_REVIEW_GATE_SCHEMA:
        return None, "review_policy_invalid"
    policy_value = policy.get("policy")
    if (
        not isinstance(policy_value, str)
        or policy_value.strip().lower() != RECORDED_REVIEW_POLICY
    ):
        return None, "review_policy_invalid"
    recorders = policy.get("allowed_recorders")
    branches = policy.get("allowed_base_branches")
    if (
        not isinstance(recorders, list)
        or not recorders
        or any(not isinstance(item, str) or not GH_LOGIN_PATTERN.fullmatch(item.strip()) for item in recorders)
    ):
        return None, "review_policy_invalid"
    if (
        not isinstance(branches, list)
        or not branches
        or any(not isinstance(item, str) or not item.strip() for item in branches)
    ):
        return None, "review_policy_invalid"
    folded_recorders = [item.strip().lower() for item in recorders]
    if len(folded_recorders) != len(set(folded_recorders)):
        return None, "review_policy_invalid"
    normalized_branches = [item.strip() for item in branches]
    if len(normalized_branches) != len(set(normalized_branches)):
        return None, "review_policy_invalid"
    if base_ref.strip() not in normalized_branches:
        return None, "base_branch_not_allowlisted"
    return {
        "allowed_recorders": [item.strip() for item in recorders],
        "allowed_base_branches": normalized_branches,
    }, None


def _gh_pr_reviews(repo: str, pr: int) -> list[Any] | None:
    rc, out, _ = _run_gh(
        ["api", f"repos/{repo}/pulls/{pr}/reviews", "--paginate", "--slurp"]
    )
    if rc != 0:
        return None
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, list):
        return None
    if payload and all(isinstance(page, list) for page in payload):
        flattened: list[Any] = []
        for page in payload:
            flattened.extend(page)
        return flattened
    return payload


def _parse_rfc3339(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _sort_and_validate_reviews(reviews: list[Any]) -> list[dict[str, Any]] | None:
    ordered: list[tuple[bool, datetime, int, int, dict[str, Any]]] = []
    seen_ids: set[int] = set()
    minimum = datetime.min.replace(tzinfo=UTC)
    for index, review in enumerate(reviews):
        if not isinstance(review, dict):
            return None
        state = review.get("state")
        state_text = state.strip().upper() if isinstance(state, str) else ""
        body = review.get("body") if isinstance(review.get("body"), str) else ""
        relevant = state_text in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") or body.strip().startswith(
            INDEPENDENT_REVIEW_MARKER
        )
        if not relevant:
            ordered.append((False, minimum, 0, index, review))
            continue
        review_id = review.get("id")
        if (
            not isinstance(review_id, int)
            or isinstance(review_id, bool)
            or review_id <= 0
            or review_id in seen_ids
        ):
            return None
        seen_ids.add(review_id)
        submitted = _parse_rfc3339(review.get("submitted_at"))
        if submitted is None:
            return None
        ordered.append((True, submitted, review_id, index, review))
    ordered.sort(key=lambda item: (0 if item[0] else 1, item[1], item[2], item[3]))
    return [item[4] for item in ordered]


def _has_active_changes_requested(reviews: list[dict[str, Any]]) -> bool:
    latest: dict[str, str] = {}
    for review in reviews:
        state = review.get("state")
        state_text = state.strip().upper() if isinstance(state, str) else ""
        if state_text not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            continue
        user = review.get("user")
        login = ""
        if isinstance(user, dict) and isinstance(user.get("login"), str):
            login = user["login"].strip().lower()
        if not login:
            if state_text == "CHANGES_REQUESTED":
                return True
            continue
        latest[login] = state_text
    return any(state == "CHANGES_REQUESTED" for state in latest.values())


def _valid_https_refs(refs: Any) -> bool:
    if not isinstance(refs, list) or not refs:
        return False
    for ref in refs:
        if not isinstance(ref, str):
            return False
        text = ref.strip()
        if not text or any(ch.isspace() for ch in text):
            return False
        try:
            parsed = urllib.parse.urlparse(text)
            hostname = parsed.hostname
        except ValueError:
            return False
        if (
            parsed.scheme != "https"
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            return False
    return True


def _non_empty_strings(values: Any) -> bool:
    return (
        isinstance(values, list)
        and len(values) > 0
        and all(isinstance(value, str) and bool(value.strip()) for value in values)
    )


def _decode_independent_review_receipt(body: Any) -> tuple[dict[str, Any] | None, bool, str | None]:
    trimmed = str(body or "").strip()
    if not trimmed.startswith(INDEPENDENT_REVIEW_MARKER):
        return None, False, None
    raw = trimmed[len(INDEPENDENT_REVIEW_MARKER):].strip()
    if not raw:
        return None, True, "empty receipt"
    try:
        receipt = _strict_json_loads(raw)
    except Exception as exc:  # noqa: BLE001
        return None, True, f"invalid receipt JSON: {exc}"
    if not isinstance(receipt, dict):
        return None, True, "receipt root must be an object"
    extra = set(receipt) - RECEIPT_KEYS
    if extra:
        return None, True, f"unknown receipt fields: {sorted(extra)}"
    for identity_key in ("reviewer", "implementer"):
        if identity_key in receipt:
            identity = receipt[identity_key]
            if not isinstance(identity, dict) or set(identity) - IDENTITY_KEYS:
                return None, True, f"invalid {identity_key} object"
    if "findings" in receipt:
        findings = receipt["findings"]
        if not isinstance(findings, list):
            return None, True, "findings must be an array"
        for finding in findings:
            if not isinstance(finding, dict) or set(finding) - FINDING_KEYS:
                return None, True, "invalid finding object"
    return receipt, True, None


def _validate_independent_review_receipt_history(
    repo: str,
    pr: int,
    allowed_recorders: set[str],
    recorder_login: str,
    receipt: dict[str, Any],
) -> str | None:
    if receipt.get("schema_version") != INDEPENDENT_REVIEW_SCHEMA:
        return "unsupported receipt schema"
    receipt_repo = receipt.get("repository")
    if not isinstance(receipt_repo, str) or receipt_repo.strip().lower() != repo.lower():
        return "receipt repository mismatch"
    receipt_pr = receipt.get("pull_request")
    if (
        not isinstance(receipt_pr, int)
        or isinstance(receipt_pr, bool)
        or receipt_pr != pr
    ):
        return "receipt pull_request mismatch"
    if not _normalize_hex40(receipt.get("head_sha")) or not _normalize_hex40(receipt.get("base_sha")):
        return "receipt head/base binding incomplete"
    base_ref = receipt.get("base_ref")
    if not isinstance(base_ref, str) or not base_ref.strip():
        return "receipt base_ref missing"
    recorder = receipt.get("recorder")
    login_lower = recorder_login.strip().lower()
    if (
        not isinstance(recorder, str)
        or recorder.strip().lower() != login_lower
        or login_lower not in allowed_recorders
    ):
        return "receipt recorder untrusted"
    if receipt.get("independent") is not True:
        return "receipt not independent"
    reviewer = receipt.get("reviewer")
    implementer = receipt.get("implementer")
    if not isinstance(reviewer, dict) or not isinstance(implementer, dict):
        return "receipt identities missing"
    for identity in (reviewer, implementer):
        if (
            not isinstance(identity.get("id"), str)
            or not identity["id"].strip()
            or not isinstance(identity.get("run_ref"), str)
            or not identity["run_ref"].strip()
            or identity.get("kind") not in ("human", "ai")
        ):
            return "receipt identity incomplete"
    if reviewer["id"].strip().lower() == implementer["id"].strip().lower():
        return "reviewer and implementer IDs not distinct"
    if reviewer["run_ref"].strip().lower() == implementer["run_ref"].strip().lower():
        return "reviewer and implementer run refs not distinct"
    verdict = receipt.get("verdict")
    if verdict not in ("GO", "BLOCKED"):
        return "receipt verdict invalid"
    if not _valid_https_refs(receipt.get("evidence_refs")):
        return "receipt evidence_refs invalid"
    if not _non_empty_strings(receipt.get("limitations")):
        return "receipt limitations invalid"
    findings = receipt.get("findings")
    if not isinstance(findings, list):
        return "receipt findings invalid"
    seen_finding_ids: set[str] = set()
    has_open_blocking = False
    for finding in findings:
        if not isinstance(finding, dict) or set(finding) - FINDING_KEYS:
            return "receipt finding invalid"
        finding_id = finding.get("id")
        summary = finding.get("summary")
        severity = finding.get("severity")
        status = finding.get("status")
        if (
            not isinstance(finding_id, str)
            or not finding_id.strip()
            or not isinstance(summary, str)
            or not summary.strip()
            or severity not in ("blocking", "non_blocking")
            or status not in ("open", "resolved")
        ):
            return "receipt finding incomplete"
        key = finding_id.strip()
        if key in seen_finding_ids:
            return "duplicate finding id"
        seen_finding_ids.add(key)
        if status == "resolved" and not _valid_https_refs(finding.get("evidence_refs")):
            return "resolved finding missing evidence refs"
        if severity == "blocking" and status == "open":
            has_open_blocking = True
    if verdict == "GO" and has_open_blocking:
        return "GO receipt with open blocking findings"
    if verdict == "BLOCKED" and not has_open_blocking:
        return "BLOCKED receipt without open blocking finding"
    supersedes = receipt.get("supersedes_review_ids")
    if supersedes is not None:
        if not isinstance(supersedes, list):
            return "supersedes_review_ids invalid"
        seen_superseded: set[int] = set()
        for item in supersedes:
            if (
                not isinstance(item, int)
                or isinstance(item, bool)
                or item <= 0
                or item in seen_superseded
            ):
                return "supersedes_review_ids invalid"
            seen_superseded.add(item)
    return None


def _evaluate_live_review_gate(
    repo: str,
    pr: int,
    live_head: str,
    live_base_sha: str,
    live_base_ref: str,
    policy: dict[str, Any],
    reviews: list[Any],
) -> tuple[int, str, str | None, dict[str, Any]]:
    sorted_reviews = _sort_and_validate_reviews(reviews)
    if sorted_reviews is None:
        return EXIT_STRUCTURAL_FAIL, "UNOBSERVABLE", "review_evidence_unavailable", {}
    if _has_active_changes_requested(sorted_reviews):
        return EXIT_UNMET_EVIDENCE, "CHANGES_REQUIRED", "review_changes_requested", {}

    allowed_recorders = {item.strip().lower() for item in policy["allowed_recorders"]}
    unresolved_malformed: dict[int, str] = {}
    unresolved_findings: set[tuple[str, str, str]] = set()
    latest: dict[str, Any] | None = None
    stale = False
    for review in sorted_reviews:
        receipt, marked, decode_error = _decode_independent_review_receipt(review.get("body"))
        if not marked:
            continue
        user = review.get("user")
        login = ""
        if isinstance(user, dict) and isinstance(user.get("login"), str):
            login = user["login"].strip()
        login_lower = login.lower()
        if login_lower not in allowed_recorders:
            continue
        review_id = review.get("id")
        if not isinstance(review_id, int) or isinstance(review_id, bool) or review_id <= 0:
            unresolved_malformed[0] = login_lower
            latest = {"status": "invalid"}
            continue
        state = review.get("state")
        state_text = state.strip().upper() if isinstance(state, str) else ""
        commit_id = review.get("commit_id")
        commit_text = commit_id.strip().lower() if isinstance(commit_id, str) else ""
        history_error = decode_error
        if history_error is None and receipt is not None:
            history_error = _validate_independent_review_receipt_history(
                repo, pr, allowed_recorders, login, receipt
            )
        if (
            state_text != "COMMENTED"
            or history_error is not None
            or receipt is None
            or commit_text != str(receipt.get("head_sha") or "").strip().lower()
        ):
            unresolved_malformed[review_id] = login_lower
            latest = {"status": "invalid"}
            continue
        reviewer = receipt["reviewer"]
        reviewer_id = str(reviewer["id"]).strip()
        current = (
            _normalize_hex40(receipt.get("head_sha")) == live_head
            and _normalize_hex40(receipt.get("base_sha")) == live_base_sha
            and str(receipt.get("base_ref") or "").strip() == live_base_ref.strip()
        )
        if not current:
            stale = True
        staged_malformed = dict(unresolved_malformed)
        staged_findings = set(unresolved_findings)
        supersedes = receipt.get("supersedes_review_ids") or []
        if any(staged_malformed.get(sid) != login_lower for sid in supersedes):
            unresolved_malformed[review_id] = login_lower
            latest = {"status": "invalid"}
            continue
        for sid in supersedes:
            staged_malformed.pop(sid, None)
        reviewer_key = str(reviewer["id"]).strip().lower()
        invalid_finding = False
        for finding in receipt["findings"]:
            if finding["severity"] != "blocking":
                continue
            finding_key = (login_lower, reviewer_key, str(finding["id"]).strip())
            if finding["status"] == "open":
                staged_findings.add(finding_key)
            elif finding["status"] == "resolved":
                if finding_key not in staged_findings:
                    unresolved_malformed[review_id] = login_lower
                    latest = {"status": "invalid"}
                    invalid_finding = True
                    break
                staged_findings.remove(finding_key)
        if invalid_finding:
            continue
        unresolved_malformed = staged_malformed
        unresolved_findings = staged_findings
        if receipt["verdict"] == "BLOCKED":
            if current:
                latest = {"status": "blocked"}
            continue
        if current:
            latest = {
                "status": "approved",
                "review_id": review_id,
                "recorder": login,
                "reviewer_id": reviewer_id,
            }

    if unresolved_malformed:
        return EXIT_STRUCTURAL_FAIL, "UNOBSERVABLE", "recorded_review_invalid", {}
    if unresolved_findings:
        return EXIT_UNMET_EVIDENCE, "CHANGES_REQUIRED", "recorded_review_blocked", {}
    if latest is not None and latest.get("status") == "approved":
        return 0, "APPROVED", None, latest
    if latest is not None and latest.get("status") == "invalid":
        return EXIT_STRUCTURAL_FAIL, "UNOBSERVABLE", "recorded_review_invalid", {}
    if latest is not None and latest.get("status") == "blocked":
        return EXIT_UNMET_EVIDENCE, "CHANGES_REQUIRED", "recorded_review_blocked", {}
    if stale:
        return EXIT_STRUCTURAL_FAIL, "UNOBSERVABLE", "recorded_review_stale", {}
    return EXIT_STRUCTURAL_FAIL, "UNOBSERVABLE", "review_required_but_absent", {}


def cmd_start(args: argparse.Namespace) -> int:
    impl_id = str(args.implementer_run_id or "").strip()
    head_sha = str(args.head_sha or "").strip()
    if not impl_id or not head_sha:
        print("ERROR: --implementer-run-id and --head-sha are required", file=sys.stderr)
        return 2

    context = (
        f"PR #{args.pr} head={head_sha} independent observation-based review. "
        "원본 밖의 독립 사본에서만 시험하고 원본에 쓰지 마십시오. 코드 리뷰 소견만으로는 통과시킬 수 없습니다. "
        "확인됨이면 recommended_action: approve, 그 외에는 recommended_action: request_changes를 별도 한 줄에 적으십시오. "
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

    # Retain run bindings, but never combine observations from separate results.
    for key in ("acceptance_criteria", "falsification_check", "code_notes", "evidence_failures", "error", "raw_runner_status"):
        evidence.pop(key, None)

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
    evidence: dict[str, Any] | None = None
    evidence_path = getattr(args, "evidence", None)
    if evidence_path is not None:
        if not evidence_path.is_file():
            print(f"FAIL review-gate: missing evidence file: {evidence_path}", file=sys.stderr)
            return EXIT_STRUCTURAL_FAIL
        try:
            loaded = _read_evidence(evidence_path)
        except Exception as exc:  # noqa: BLE001
            print(f"FAIL review-gate: unreadable evidence file: {exc}", file=sys.stderr)
            return EXIT_STRUCTURAL_FAIL
        if not isinstance(loaded, dict):
            print("FAIL review-gate: evidence file must contain a JSON object", file=sys.stderr)
            return EXIT_STRUCTURAL_FAIL
        evidence = loaded

    pr_value = getattr(args, "pr", None)
    if pr_value is None and evidence is not None:
        candidate = evidence.get("pr")
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            pr_value = candidate
    if not isinstance(pr_value, int) or isinstance(pr_value, bool) or pr_value <= 0:
        print("usage: verify-merge requires --pr (or evidence with a positive integer pr)", file=sys.stderr)
        return 2

    repo_value = getattr(args, "repo", None)
    if not repo_value and evidence is not None and isinstance(evidence.get("repo"), str):
        repo_value = evidence["repo"]
    repo = str(repo_value or DEFAULT_REPO).strip()
    if not REPO_PATTERN.fullmatch(repo):
        print("usage: invalid --repo format (expected OWNER/REPO)", file=sys.stderr)
        return 2

    expected_head = ""
    requested_head = getattr(args, "head_sha", None)
    if requested_head:
        expected_head = _normalize_hex40(requested_head)
        if not expected_head:
            print("usage: --head-sha must be a 40-character hex commit SHA", file=sys.stderr)
            return 2

    metadata = _gh_pr_metadata(repo, pr_value)
    if metadata is None:
        _print_state("UNOBSERVABLE", "pr_metadata_unavailable")
        return EXIT_STRUCTURAL_FAIL
    live_head = metadata["head_sha"]
    live_base_sha = metadata["base_sha"]
    live_base_ref = metadata["base_ref"]
    if expected_head and expected_head != live_head:
        _print_state("UNOBSERVABLE", "head_mismatch")
        return EXIT_STRUCTURAL_FAIL
    if evidence is not None:
        evidence_head = evidence.get("head_sha")
        if evidence_head not in (None, ""):
            if _normalize_hex40(evidence_head) != live_head:
                _print_state("UNOBSERVABLE", "head_mismatch")
                return EXIT_STRUCTURAL_FAIL

    # Unconditional base-tip equality before any policy read. This is not narrowed to
    # policy-file drift: non-policy base commits can change verification behavior too.
    live_base_tip = _gh_live_base_tip(repo, live_base_ref)
    if not live_base_tip:
        _print_state("UNOBSERVABLE", "live_base_tip_unavailable")
        return EXIT_STRUCTURAL_FAIL
    if live_base_tip != live_base_sha:
        _print_state("UNOBSERVABLE", "base_sha_stale")
        return EXIT_STRUCTURAL_FAIL

    raw_policy, policy_error = _gh_base_policy_text(repo, live_base_sha)
    if raw_policy is None or policy_error is not None:
        _print_state("UNOBSERVABLE", policy_error or "review_policy_not_configured")
        return EXIT_STRUCTURAL_FAIL
    policy, policy_error = _validate_review_gate_policy(raw_policy, live_base_ref)
    if policy is None or policy_error is not None:
        _print_state("UNOBSERVABLE", policy_error or "review_policy_invalid")
        return EXIT_STRUCTURAL_FAIL

    reviews = _gh_pr_reviews(repo, pr_value)
    if reviews is None:
        _print_state("UNOBSERVABLE", "review_evidence_unavailable")
        return EXIT_STRUCTURAL_FAIL
    code, state, reason, details = _evaluate_live_review_gate(
        repo, pr_value, live_head, live_base_sha, live_base_ref, policy, reviews
    )
    if code != 0:
        _print_state(state, reason)
        return code

    if evidence is not None:
        structural_failures = verify_merge_evidence(evidence, live_head)
        if structural_failures:
            out = {
                "status": "fail",
                "state": evidence.get("state"),
                "verdict": evidence.get("verdict"),
                "head_sha": evidence.get("head_sha"),
                "current_head_sha": live_head,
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
                "current_head_sha": live_head,
                "implementer_run_id": evidence.get("implementer_run_id"),
                "reviewer_run_id": evidence.get("reviewer_run_id"),
                "failures": obs_failures,
            }
            print(json.dumps(out, ensure_ascii=False))
            for msg in obs_failures:
                print(f"FAIL observation-gate: {msg}", file=sys.stderr)
            return EXIT_UNMET_EVIDENCE

    _print_state(
        "APPROVED",
        review_id=details.get("review_id"),
        recorder=details.get("recorder"),
        reviewer_id=details.get("reviewer_id"),
        head=live_head,
        base=live_base_sha,
    )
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
    p_start.add_argument("--repo", default=DEFAULT_REPO)
    p_start.add_argument("--dry-run", action="store_true")
    p_start.set_defaults(func=cmd_start)

    p_collect = sub.add_parser("collect", help="Collect reviewer status/output into distinct lifecycle states")
    p_collect.add_argument("--ticket", type=int, required=True)
    p_collect.add_argument("--evidence", type=pathlib.Path, required=True)
    p_collect.add_argument("--repo", default=DEFAULT_REPO)
    p_collect.set_defaults(func=cmd_collect)

    p_verify = sub.add_parser(
        "verify-merge",
        help="Live-verify remote PR head/base, unconditional base tip freshness, base policy, and actual Gira receipt before merge",
    )
    p_verify.add_argument("--pr", type=int, default=None)
    p_verify.add_argument("--repo", default=None)
    p_verify.add_argument("--head-sha", default=None)
    p_verify.add_argument("--evidence", type=pathlib.Path, default=None)
    p_verify.set_defaults(func=cmd_verify_merge)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
