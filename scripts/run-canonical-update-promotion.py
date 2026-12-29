#!/usr/bin/env python3
"""Prepare owned, reviewable canonical update PRs from frozen processor runs.

The workflow caller validates the immutable #657 state/artifact handoff,
refreshes source-bound release evidence with the pinned native CLI, uploads
only the candidate LFS object, proves it from an empty storage root, and then
uses Git/API compare-and-swap checks before advancing an owned PR. It never
merges or publishes to Hugging Face.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import selectors
import shutil
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Mapping, Sequence
from typing import Any

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import atomic_output

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

PROCESSOR_SCHEMA = "datapan.upstream-catalogue-checkpoint.v1"
JOURNAL_SCHEMA = "datapan.canonical-update-promotion-journal.v1"
JOURNAL_PATH = pathlib.Path("reports/canonical-update-promotion-receipt.json")
STATE_BRANCH = "automation/canonical-update-state"
PROCESSOR_STATE_ROOT = pathlib.PurePosixPath(".datapan/upstream-catalogue-state")
PROCESSOR_WORKFLOW_NAME = "Process upstream catalogue"
PROCESSOR_WORKFLOW_PATH = ".github/workflows/upstream-catalogue-process.yml"
PROCESSOR_ARTIFACT_PREFIX = "upstream-catalogue-processing-"
VERIFY_WORKFLOW_PATH = ".github/workflows/verify-release.yml"
GITHUB_API_VERSION = "2026-03-10"
CI_EXPECTATION_UNSET = object()
STATE_EXPECTATION_UNSET = object()
PROCESSING_PREFIX = "upstream-catalogue-processing-"
PROMOTION_ISSUE_MARKER = "datapan-canonical-update-issue:v1:"
REVIEW_DIR = pathlib.Path("reports/data-go-kr/upstream-catalogue-review")
MAX_PROCESSOR_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_PROCESSOR_BUNDLE_BYTES = 2 * 1024 * 1024 * 1024
MAX_PROCESSOR_ARTIFACT_PAGES = 10
PROCESSOR_INPUT_PROVENANCE = {
    "policy_sha256": "policy/source-refresh.json",
    "adapter_revision": "data/provider-index.json",
    "generator_revision": "scripts/process-upstream-catalogue-candidate.py",
    "extractor_revision": "scripts/generate-batch-link-detail-registry-patches.py",
}
PROCESSOR_COMPOSITION_INPUTS = {
    "registry_schema": "schemas/datapan.specs.v1.schema.json",
    "provider_index_schema": "schemas/datapan.provider-index.v1.schema.json",
    "diff_schema": "schemas/datapan.catalog-diff.v1.schema.json",
    "refresh_evidence_schema": "schemas/datapan.upstream-refresh-evidence.v1.schema.json",
    "enrichment_evidence_schema": "schemas/datapan.catalogue-enrichment-evidence.v1.schema.json",
    "composer": "scripts/compose-upstream-catalogue-candidate.py",
    "receipt_schema": "schemas/datapan.catalogue-composition-receipt.v1.schema.json",
}
# The last admitted composer before #746 emitted no LINK contract projection.
# Its exact source identity is the only historical encoding accepted below;
# other producer revisions must carry the current complete projection.
HISTORICAL_LINK_CONTRACT_COMPOSER = {
    "bytes": 78840,
    "sha256": "bf55d918b9763512b59c00ae4ff252342ec48b0ee687f46926a34448d5bbdc53",
}
PROCESSOR_COMPOSER_READ_TIMEOUT_SECONDS = 10.0
MAX_PROCESSOR_COMPOSER_BYTES = 1024 * 1024
MAX_PROCESSOR_COMPOSER_STDERR_BYTES = 64 * 1024
PROCESSOR_COMPOSER_TERMINATE_GRACE_SECONDS = 0.25
HISTORICAL_LINK_CONTRACT_REQUIRED_EVIDENCE = [
    "current_link_detail_page",
    "operation_source_provenance",
    "registered_adapter_host",
]
PROCESSOR_COMPATIBILITY_FILES = (
    *PROCESSOR_INPUT_PROVENANCE.values(),
    "contracts/provider-operation-declarations/data-go-kr-15056854-oa-109-search-last-train-time.v1.json",
    "contracts/provider-operation-declarations/data-go-kr-15056854-historical-subject-0085.v1.json",
    ".github/workflows/upstream-catalogue-process.yml",
    ".github/workflows/upstream-catalog-refresh.yml",
    "scripts/upstream-catalogue-state-branch.py",
    "scripts/upstream_catalogue_handoff.py",
    "scripts/upstream_catalogue_expiry.py",
    "scripts/seoul_oa109_operation_declaration.py",
    "scripts/generate-seoul-oa109-subject-snapshot.py",
    "scripts/compose-upstream-catalogue-candidate.py",
    "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json",
    "schemas/datapan.catalogue-composition-receipt.v1.schema.json",
    *PROCESSOR_COMPOSITION_INPUTS.values(),
)
GENERATED_FILE_ALLOWLIST = frozenset({
    "data/data-go-kr.registry.json", "manifest.json", "schemas/index.json",
    "policy/data-go-kr-operation-denominator-expectation.json",
    "reports/catalog-diff.json", "reports/catalog-audit.json", "reports/error-catalog.json",
    "reports/dependencies.json", "reports/adapter-targets.json", "reports/provider-backlog.json",
    "reports/route-disposition.json", "reports/coverage.json", "reports/verification-plan.json",
    "reports/data-go-kr/operation-denominator.json", "reports/data-go-kr/operation-manifest.json",
    "reports/operation-denominator-rollup.json", "reports/current-runtime-evidence-projection.json",
    "reports/runtime-freshness-queue.json", "reports/health-probe-catalog.json",
    "reports/diagnostic-current-source-applicability.json",
    "fixtures/health-probe-catalog/cli-health-probe-v1.json", "reports/data-go-kr/runtime-evidence-growth.json",
    "drafts/operation-assertion-policies/operation-assertion-policies.v1.json",
    "fixtures/operation-assertion-policies/datapan-health-consumer-proof.v1.json",
    "drafts/operation-assertion-policies/release-manifest.v1.json",
    "drafts/operation-assertion-policies/release-candidate.v1.json",
    "drafts/diagnostic-envelope/release-candidate/diagnostic-release-candidate.v1.json",
    "schemas/datapan.diagnostic-envelope.v1.schema.json", "policy/diagnostic-envelope-consumer-contract.v1.json",
    "policy/data-go-kr-diagnostic-evidence-mapping.v1.json", "policy/diagnostic-cause-action-vocabulary.v1.json",
    "reports/diagnostic-publication-readiness.json",
    "reports/diagnostic-consumer-compatibility/datapan-cli.v1.json",
    "reports/diagnostic-consumer-compatibility/datapan-health.v1.json",
    "reports/diagnostic-consumer-compatibility/datapan-web.v1.json",
    "reports/sustainable-coverage.json", "README.md",
    "reports/source-contract-rollup.json", "reports/error-action-routing-rollup.json",
    "reports/failure-recovery-rollup.json", "reports/source-report-inventory.json",
    "reports/source-runtime-evidence-rollup.json", "docs/source-runtime-readiness.md",
    "reports/source-runtime-remediation-map.json", "reports/credential-runtime-evidence-policy.json",
    "reports/credential-runtime-collection-preflight.json", "reports/credential-runtime-runner-readiness.json",
    "reports/credential-runtime-receipt-collection-queue.json", "reports/credential-runtime-review-handoff.json",
    "reports/credential-runtime-collection-execution-plan.json", "reports/release-consumer-compatibility.json",
    "reports/credential-runtime-manual-review-technical-rebinding.json",
    "reports/credential-runtime-manual-review-acceptance.json",
    "reports/credential-runtime-manual-review-acceptance-packet.json",
    "reports/registry-impact-plan.json", "reports/release-distribution-footprint.json",
    "reports/release-shard-consumer-proof.json", "reports/release-operational-pressure.json",
    "reports/release-consumer-decision.json", "docs/release-ledger-goal-completion-audit.json",
    "reports/release-goal-finish-preflight.json", "reports/release-goal-continuation-queue.json",
    "reports/release-goal-operating-contract.json", "reports/release-assembly-receipt.json",
    "reports/health-runtime-observation-plan.v1.json", "reports/release-version-decision.json",
    "reports/regional-baseline-source-provenance.json", "fixtures/source-provenance/regional-baseline-v0-pin.json",
})
REQUIRED_PROCESSOR_FILES = (
    "composed-candidate.registry.json",
    "ready-scope.registry.json",
    "semantic-diff.json",
    "regeneration-queue.json",
    "quarantine.json",
    "composition-receipt.json",
    "upstream-catalogue-enrichment-evidence.json",
    "upstream-catalogue-processing-result.json",
)


class PromotionError(RuntimeError):
    pass


class ProcessorCandidateError(PromotionError):
    """One retained B generation is unusable; later durable generations may proceed."""


class ProcessorArtifactUnavailable(ProcessorCandidateError):
    pass


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def file_sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_object(path: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PromotionError(f"invalid required JSON input: {path}") from exc
    if not isinstance(value, dict):
        raise PromotionError(f"required JSON input must be an object: {path}")
    return value


def load_json_value(path: pathlib.Path) -> Any:
    """Load one required JSON document without imposing an object root."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PromotionError(f"invalid required JSON input: {path}") from exc


def load_module(path: pathlib.Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise PromotionError(f"cannot load required helper: {path}")
    module = importlib.util.module_from_spec(spec)
    missing = object()
    previous = sys.modules.get(name, missing)
    # Some helpers define dataclasses (and other decorators) that resolve
    # their module through sys.modules while the class body is executing.
    # Match normal import semantics, and avoid leaving a half-initialized
    # module behind when execution fails.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        if previous is missing:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
        raise
    return module


def load_canonical_update_pr(root: pathlib.Path) -> Any:
    """Load the shared canonical composition and promotion validator."""
    return load_module(root / "scripts/canonical_update_pr.py", "canonical_update_pr")


def command(
    argv: Sequence[str],
    cwd: pathlib.Path,
    *,
    allowed_returncodes: frozenset[int] = frozenset({0}),
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    print(f"+ [{cwd}] {shlex.join(tuple(argv))}", flush=True)
    result = subprocess.run(tuple(argv), cwd=cwd, text=True, capture_output=True, check=False, env=dict(env) if env else None)
    if result.returncode not in allowed_returncodes:
        # Authenticated Git LFS failures can contain signed URLs; report only
        # the command identity and exit code, never provider response text.
        raise PromotionError(f"command failed ({result.returncode}): {shlex.join(tuple(argv))}")
    return result




def verify_processor_checkpoint(value: dict[str, Any], schema_path: pathlib.Path) -> dict[str, Any]:
    import jsonschema

    if value.get("schema_version") != PROCESSOR_SCHEMA:
        raise PromotionError("processor state uses an unsupported checkpoint schema")
    schema = load_object(schema_path)
    jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(value)
    unsigned = dict(value)
    claimed = unsigned.pop("checkpoint_sha256", None)
    if claimed != hashlib.sha256(canonical_json(unsigned)).hexdigest():
        raise PromotionError("processor checkpoint digest is invalid")
    generation_inputs = value.get("generation_inputs")
    if not isinstance(generation_inputs, Mapping):
        raise PromotionError("processor checkpoint lacks generation input provenance")
    if (
        generation_inputs.get("source_id") != value.get("source_id")
        or generation_inputs.get("source_scope") != value.get("source_scope")
    ):
        raise PromotionError("processor checkpoint generation source identity is inconsistent")
    expected_generation_id = hashlib.sha256(canonical_json(generation_inputs)).hexdigest()
    if value.get("generation_id") != expected_generation_id:
        raise PromotionError("processor checkpoint generation id does not bind its immutable inputs")
    return value


def locate_processor_checkpoint(
    state_root: pathlib.Path,
    processor_run_id: str,
    *,
    repository: str,
    workflow_run_id: str,
    artifact_id: str,
    schema_path: pathlib.Path,
) -> tuple[pathlib.Path, dict[str, Any]]:
    source_root = state_root / "sources/data_go_kr/generations"
    matches = []
    for path in sorted(source_root.glob("*.json")):
        checkpoint = verify_processor_checkpoint(load_object(path), schema_path)
        locator = checkpoint.get("output_artifact", {})
        if locator.get("run_id") == workflow_run_id and locator.get("name") == f"{PROCESSING_PREFIX}{processor_run_id}":
            matches.append((path, checkpoint))
    if len(matches) != 1:
        raise PromotionError("processor state does not contain exactly one artifact locator for this workflow attempt")
    path, checkpoint = matches[0]
    locator = checkpoint["output_artifact"]
    if locator.get("repository", "").lower() != repository.lower():
        raise PromotionError("processor artifact locator repository does not match this workflow")
    if str(locator.get("artifact_id")) != str(artifact_id):
        raise PromotionError("processor artifact id differs from the final CAS-published checkpoint")
    if checkpoint.get("status") not in {"ready", "no-change", "retry", "quarantined"}:
        raise PromotionError(f"processor state is not reviewable: {checkpoint.get('status')}")
    if not locator.get("bundle_manifest_sha256"):
        raise PromotionError("processor checkpoint has no output bundle manifest digest")
    return path, checkpoint


def parse_utc_timestamp(value: Any, label: str) -> dt.datetime:
    if not isinstance(value, str) or not value:
        raise PromotionError(f"{label} timestamp is missing")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PromotionError(f"{label} timestamp is invalid") from exc
    if parsed.tzinfo is None:
        raise PromotionError(f"{label} timestamp must include a timezone")
    return parsed.astimezone(dt.timezone.utc)


def processor_attempt_from_locator(checkpoint: Mapping[str, Any]) -> tuple[str, str, str]:
    locator = checkpoint.get("output_artifact")
    if not isinstance(locator, Mapping):
        raise PromotionError("ready processor checkpoint has no artifact locator")
    run_id = str(locator.get("run_id", ""))
    name = str(locator.get("name", ""))
    match = re.fullmatch(r"upstream-catalogue-processing-([0-9]{6,20})-([1-9][0-9]*)", name)
    if not re.fullmatch(r"[0-9]{6,20}", run_id) or not match or match.group(1) != run_id:
        raise PromotionError("ready processor artifact name does not bind one exact run attempt")
    return run_id, match.group(2), name


def validate_trusted_processor_run(
    value: Mapping[str, Any],
    *,
    repository: str,
    run_id: str,
    attempt: str,
    default_branch: str,
    expected_head_sha: str | None = None,
) -> dict[str, Any]:
    """Validate one exact completed B attempt from GitHub's run API."""
    path = str(value.get("path", "")).split("@", 1)[0]
    run_repository = value.get("repository")
    head_repository = value.get("head_repository")
    run_repository_name = run_repository.get("full_name") if isinstance(run_repository, Mapping) else None
    repository_name = head_repository.get("full_name") if isinstance(head_repository, Mapping) else None
    source_sha = str(value.get("head_sha", ""))
    if (
        str(value.get("id", "")) != run_id
        or str(value.get("run_attempt", "")) != attempt
        or value.get("name") != PROCESSOR_WORKFLOW_NAME
        or path != PROCESSOR_WORKFLOW_PATH
        or str(run_repository_name or "").casefold() != repository.casefold()
        or str(repository_name or "").lower() != repository.lower()
        or value.get("head_branch") != default_branch
        or value.get("event") not in {"schedule", "workflow_run", "workflow_dispatch"}
        or value.get("status") != "completed"
        or value.get("conclusion") != "success"
        or not re.fullmatch(r"[a-f0-9]{40}", source_sha)
        or (expected_head_sha is not None and source_sha != expected_head_sha)
    ):
        raise PromotionError("processor run is not the exact trusted successful default-branch attempt")
    return dict(value)


def utc_now() -> dt.datetime:
    """Return the current UTC timestamp (centralized so tests can inject a deterministic clock)."""
    return dt.datetime.now(dt.timezone.utc)


def validate_processor_artifact_metadata(
    artifact: Mapping[str, Any],
    checkpoint: Mapping[str, Any],
    run: Mapping[str, Any],
    *,
    repository: str,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    locator = checkpoint.get("output_artifact")
    if not isinstance(locator, Mapping):
        raise PromotionError("processor checkpoint has no output artifact locator")
    run_id, _attempt, name = processor_attempt_from_locator(checkpoint)
    actual_run = artifact.get("workflow_run")
    actual_run_id = actual_run.get("id") if isinstance(actual_run, Mapping) else None
    run_head = str(run.get("head_sha", ""))
    if (
        str(locator.get("repository", "")).lower() != repository.lower()
        or str(locator.get("run_id", "")) != run_id
        or str(locator.get("artifact_id", "")) != str(artifact.get("id", ""))
        or str(locator.get("artifact_id", "")) in {"", "None"}
        or artifact.get("name") != name
        or artifact.get("expired") is not False
        or str(actual_run_id) != run_id
        or not isinstance(actual_run, Mapping)
        or actual_run.get("head_sha") != run_head
        or actual_run.get("head_branch") != run.get("head_branch")
    ):
        raise PromotionError("processor artifact metadata differs from the durable exact run locator")
    size = artifact.get("size_in_bytes")
    if isinstance(size, bool) or not isinstance(size, int) or size < 1 or size > MAX_PROCESSOR_ARCHIVE_BYTES:
        raise PromotionError("processor artifact archive size is invalid or outside the bounded download limit")
    locator_expiry = parse_utc_timestamp(locator.get("expires_at"), "durable processor artifact expiry")
    actual_expiry = parse_utc_timestamp(artifact.get("expires_at"), "processor artifact expiry")
    current = now or utc_now()
    if actual_expiry != locator_expiry or actual_expiry <= current:
        raise PromotionError("processor artifact is expired or its expiry differs from the durable locator")
    digest = artifact.get("digest")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)):
        raise PromotionError("processor artifact archive digest metadata is malformed")
    return dict(artifact)





def gh_rest_json(root: pathlib.Path, endpoint: str, *arguments: str) -> Any:
    argv = (
        "gh", "api", "--header", f"X-GitHub-Api-Version: {GITHUB_API_VERSION}",
        "--header", "Accept: application/vnd.github+json", *arguments, endpoint,
    )
    print(f"+ [{root}] {shlex.join(argv)}", flush=True)
    result = subprocess.run(argv, cwd=root, text=True, capture_output=True, check=False)
    if result.returncode != 0:
        status = re.search(r"\bHTTP\s+(404|410)\b", result.stderr, flags=re.IGNORECASE)
        if status and ("/actions/runs/" in endpoint or "/actions/artifacts" in endpoint):
            raise ProcessorCandidateError("the exact processor Actions run or artifact is no longer available")
        raise PromotionError(f"GitHub REST read failed ({result.returncode})")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PromotionError("GitHub REST endpoint returned invalid JSON") from exc


def gh_rest_bytes(root: pathlib.Path, endpoint: str) -> bytes:
    argv = ("gh", "api", "--header", f"X-GitHub-Api-Version: {GITHUB_API_VERSION}",
            "--header", "Accept: application/vnd.github+json", endpoint)
    print(f"+ [{root}] {shlex.join(argv)}", flush=True)
    result = subprocess.run(argv, cwd=root, capture_output=True, check=False)
    if result.returncode != 0:
        status = re.search(rb"\bHTTP\s+(404|410)\b", result.stderr, flags=re.IGNORECASE)
        if status:
            raise ProcessorArtifactUnavailable("the exact processor artifact is no longer available")
        raise PromotionError(f"GitHub artifact API download failed ({result.returncode})")
    return result.stdout


def github_api_request(
    method: str,
    endpoint: str,
    body: Mapping[str, Any] | None = None,
) -> tuple[int, Any]:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise PromotionError("GitHub token is unavailable for the exact-head CI operation")
    base_url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    url = f"{base_url}/{endpoint.lstrip('/')}"
    payload = json.dumps(body, separators=(",", ":")).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        url,
        data=payload,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            **({"Content-Type": "application/json"} if payload is not None else {}),
        },
    )
    print(f"+ GitHub API {method} {endpoint}", flush=True)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status = int(response.status)
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        raw = exc.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PromotionError(f"GitHub API {method} transport failed for {endpoint}") from exc
    if not raw:
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return status, None


def github_api_get(endpoint: str) -> dict[str, Any]:
    status, value = github_api_request("GET", endpoint)
    if status != 200 or not isinstance(value, dict):
        raise PromotionError(f"GitHub API read failed with HTTP {status}")
    return value


def verify_release_branch_sha(repository: str, branch: str) -> str | None:
    ref = urllib.parse.quote(branch, safe="/")
    status, value = github_api_request("GET", f"repos/{repository}/git/ref/heads/{ref}")
    if status == 404:
        return None
    if status != 200 or not isinstance(value, Mapping):
        raise PromotionError(f"candidate branch API read failed with HTTP {status}")
    obj = value.get("object")
    sha = obj.get("sha") if isinstance(obj, Mapping) else None
    return str(sha) if isinstance(sha, str) else None


def list_verify_release_runs(
    repository: str,
    workflow_path: str,
    branch: str,
    event: str,
    head_sha: str,
) -> list[dict[str, Any]]:
    workflow = urllib.parse.quote(workflow_path, safe="")
    query = urllib.parse.urlencode({
        "event": event, "head_sha": head_sha, "branch": branch, "per_page": 100,
    })
    value = github_api_get(f"repos/{repository}/actions/workflows/{workflow}/runs?{query}")
    rows = value.get("workflow_runs")
    total = value.get("total_count")
    if (
        not isinstance(rows, list)
        or isinstance(total, bool)
        or not isinstance(total, int)
        or total < 0
        or total > 100
        or len(rows) != total
        or any(not isinstance(row, dict) for row in rows)
    ):
        raise PromotionError("matching verify-release run list is malformed or exceeds its bounded result limit")
    return rows


def read_verify_release_run(repository: str, run_id: int) -> dict[str, Any]:
    for _attempt_read in range(2):
        run = github_api_get(f"repos/{repository}/actions/runs/{run_id}")
        current_attempt = run.get("run_attempt")
        if isinstance(current_attempt, bool) or not isinstance(current_attempt, int) or current_attempt < 1:
            raise PromotionError("verify-release run API omitted its exact current attempt")
        jobs_query = urllib.parse.urlencode({"per_page": 100})
        jobs = github_api_get(
            f"repos/{repository}/actions/runs/{run_id}/attempts/{current_attempt}/jobs?{jobs_query}"
        )
        job_rows = jobs.get("jobs")
        job_total = jobs.get("total_count")
        if (
            not isinstance(job_rows, list)
            or isinstance(job_total, bool)
            or not isinstance(job_total, int)
            or job_total < 0
            or job_total > 100
            or len(job_rows) != job_total
            or any(not isinstance(row, dict) for row in job_rows)
        ):
            raise PromotionError("verify-release attempt jobs are malformed or exceed the bounded result limit")
        after_jobs = github_api_get(f"repos/{repository}/actions/runs/{run_id}")
        if after_jobs.get("run_attempt") != current_attempt:
            continue
        after_jobs["jobs"] = job_rows
        return after_jobs
    raise PromotionError("verify-release run attempt changed while its required jobs were being read")


def processor_run_api(root: pathlib.Path, repository: str, run_id: str, attempt: str) -> dict[str, Any]:
    value = gh_rest_json(root, f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}")
    if not isinstance(value, dict):
        raise PromotionError("processor run attempt API returned a malformed value")
    return value


def processor_artifact_api(root: pathlib.Path, repository: str, run_id: str, artifact_id: str) -> dict[str, Any] | None:
    matches: list[dict[str, Any]] = []
    total_count: int | None = None
    for page in range(1, MAX_PROCESSOR_ARTIFACT_PAGES + 1):
        payload = gh_rest_json(
            root, f"repos/{repository}/actions/runs/{run_id}/artifacts",
            "--method", "GET", "-F", "per_page=100", "-F", f"page={page}",
        )
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("artifacts"), list)
            or isinstance(payload.get("total_count"), bool)
            or not isinstance(payload.get("total_count"), int)
            or payload["total_count"] < 0
        ):
            raise PromotionError("processor artifact API returned a malformed listing")
        if total_count is None:
            total_count = payload["total_count"]
        elif total_count != payload["total_count"]:
            raise PromotionError("processor artifact API listing changed while reading bounded pages")
        matches.extend(
            row for row in payload["artifacts"]
            if isinstance(row, dict) and str(row.get("id", "")) == artifact_id
        )
        if len(matches) > 1:
            raise PromotionError("processor state resolves to duplicate GitHub artifact ids")
        if page * 100 >= total_count:
            return matches[0] if matches else None
    if total_count is not None and total_count > MAX_PROCESSOR_ARTIFACT_PAGES * 100:
        raise PromotionError("processor artifact API listing exceeded its bounded pagination limit")
    return matches[0] if matches else None


def download_processor_artifact(
    root: pathlib.Path,
    repository: str,
    metadata: Mapping[str, Any],
    output_dir: pathlib.Path,
) -> pathlib.Path:
    artifact_id = str(metadata.get("id", ""))
    raw = gh_rest_bytes(root, f"repos/{repository}/actions/artifacts/{artifact_id}/zip")
    size = metadata.get("size_in_bytes")
    if len(raw) != size:
        raise ProcessorCandidateError("downloaded processor artifact byte count differs from GitHub metadata")
    digest = metadata.get("digest")
    if isinstance(digest, str) and hashlib.sha256(raw).hexdigest() != digest.removeprefix("sha256:"):
        raise ProcessorCandidateError("downloaded processor archive digest differs from GitHub metadata")
    output_dir = output_dir.resolve()
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True)
    archive = output_dir.parent / f"{output_dir.name}.zip"
    archive.write_bytes(raw)
    expected = set(REQUIRED_PROCESSOR_FILES) | {"upstream-catalogue-checkpoint-receipt.json"}
    total = 0
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            names = [member.filename for member in members]
            if len(names) != len(set(names)) or set(names) != expected:
                raise ProcessorCandidateError("processor artifact does not contain the exact frozen bundle file set")
            for member in members:
                name = member.filename
                path = pathlib.PurePosixPath(name)
                mode = member.external_attr >> 16
                if (
                    path.is_absolute() or ".." in path.parts or "\\" in name
                    or len(path.parts) != 1 or member.is_dir() or stat.S_ISLNK(mode)
                ):
                    raise ProcessorCandidateError("processor artifact contains an unsafe path, directory, or link")
                maximum = 64 * 1024 * 1024 if name == "upstream-catalogue-checkpoint-receipt.json" else 512 * 1024 * 1024
                if member.file_size < 0 or member.file_size > maximum:
                    raise ProcessorCandidateError("processor artifact member exceeds its bounded byte limit")
                total += member.file_size
                if total > MAX_PROCESSOR_BUNDLE_BYTES:
                    raise ProcessorCandidateError("processor artifact expands beyond its bounded bundle limit")
                target = output_dir / name
                target.write_bytes(bundle.read(member))
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise ProcessorCandidateError("processor artifact is not a readable immutable ZIP bundle") from exc
    return output_dir


def validate_processor_link_metadata(
    checkpoint: Mapping[str, Any],
    bundle_dir: pathlib.Path,
    *,
    root: pathlib.Path,
    composition_baseline_sha256: str | None = None,
    composition_baseline_bytes: int | None = None,
    canonical_context: Mapping[str, Any] | None = None,
    allow_terminal_noop: bool = False,
    validate_seoul: bool = True,
) -> list[dict[str, Any]]:
    """Semantically bind unresolved resolver metadata to its checkpoint row."""
    evidence_path = bundle_dir / "upstream-catalogue-enrichment-evidence.json"
    if not evidence_path.is_file():
        detail_records = checkpoint.get("detail_records")
        if isinstance(detail_records, list) and any(
            isinstance(item, Mapping)
            and (
                "link_metadata" in item
                or isinstance(item.get("failure_diagnostic"), Mapping)
                and item["failure_diagnostic"].get("code") == "resolved_link_operation_contract_unproven"
            )
            for item in detail_records
        ):
            raise PromotionError("processor resolver checkpoint metadata is missing its enrichment evidence")
        return []
    evidence = load_object(evidence_path)
    if not isinstance(evidence, Mapping):
        raise PromotionError("processor enrichment evidence is not an object")
    try:
        import jsonschema
    except ImportError as exc:
        raise PromotionError("processor enrichment schema validator is unavailable") from exc
    try:
        enrichment_schema = load_object(root / "schemas/datapan.catalogue-enrichment-evidence.v1.schema.json")
        jsonschema.Draft202012Validator(
            enrichment_schema, format_checker=jsonschema.FormatChecker(),
        ).validate(evidence)
    except (OSError, PromotionError, jsonschema.ValidationError) as exc:
        raise PromotionError("processor enrichment evidence does not match the trusted schema") from exc
    if validate_seoul:
        validate_processor_seoul_declaration(
            checkpoint, bundle_dir, evidence, root=root,
            composition_baseline_sha256=composition_baseline_sha256,
            composition_baseline_bytes=composition_baseline_bytes,
            canonical_context=canonical_context,
            allow_terminal_noop=allow_terminal_noop,
        )
    outcomes = evidence.get("worker_outcomes", [])
    if not isinstance(outcomes, list):
        raise PromotionError("processor worker outcomes are not an array")
    metadata_outcomes = [
        item for item in outcomes if isinstance(item, Mapping) and "link_metadata" in item
    ]
    detail_records = checkpoint.get("detail_records")
    if not isinstance(detail_records, list):
        raise PromotionError("processor checkpoint detail records are invalid")
    metadata_records = [
        item for item in detail_records if isinstance(item, Mapping) and "link_metadata" in item
    ]
    for item in outcomes:
        diagnostic = item.get("failure_diagnostic") if isinstance(item, Mapping) else None
        if (
            isinstance(diagnostic, Mapping)
            and diagnostic.get("code") == "resolved_link_operation_contract_unproven"
            and "link_metadata" not in item
        ):
            raise PromotionError("processor resolver diagnostic is missing its link metadata provenance")
    for item in detail_records:
        diagnostic = item.get("failure_diagnostic") if isinstance(item, Mapping) else None
        if (
            isinstance(diagnostic, Mapping)
            and diagnostic.get("code") == "resolved_link_operation_contract_unproven"
            and "link_metadata" not in item
        ):
            raise PromotionError("processor checkpoint resolver diagnostic is missing its link metadata provenance")
    if not metadata_outcomes and not metadata_records:
        return []
    try:
        composer = load_module(
            root / "scripts/compose-upstream-catalogue-candidate.py",
            "processor_catalogue_composer_for_bundle_validation",
        )
    except (OSError, PromotionError) as exc:
        raise PromotionError("trusted processor composer is unavailable for link metadata") from exc
    helper = getattr(composer, "LINK_DETAIL_HELPERS", None)
    if helper is None or not callable(getattr(helper, "validate_link_metadata", None)):
        raise PromotionError("processor link metadata validator is unavailable")
    try:
        provider_index = load_object(root / "data/provider-index.json")
        registered = helper.registered_hosts(provider_index)
    except (OSError, PromotionError, AttributeError, TypeError) as exc:
        raise PromotionError("trusted provider host index is unavailable for link metadata") from exc
    by_id: dict[str, Mapping[str, Any]] = {}
    for item in detail_records:
        if not isinstance(item, Mapping):
            continue
        identity = str(item.get("id") or "")
        if identity:
            if identity in by_id:
                raise PromotionError("processor checkpoint has duplicate detail identities")
            by_id[identity] = item
    seen: set[str] = set()
    contract_diagnostics: list[dict[str, Any]] = []
    successful = {
        str(item.get("api_key", {}).get("id") or "")
        for item in evidence.get("records", [])
        if isinstance(item, Mapping) and isinstance(item.get("api_key"), Mapping)
    } if isinstance(evidence.get("records", []), list) else set()
    for item in metadata_outcomes:
        api_key = item.get("api_key")
        identity = str(api_key.get("id") or "") if isinstance(api_key, Mapping) else ""
        diagnostic = item.get("failure_diagnostic")
        row = by_id.get(identity)
        if (
            not identity or not isinstance(api_key, Mapping) or api_key.get("provider") != "data.go.kr"
            or identity in seen or identity in successful
            or item.get("status") != "quarantined"
            or not isinstance(diagnostic, Mapping)
            or diagnostic.get("code") != "resolved_link_operation_contract_unproven"
            or diagnostic.get("phase") != "resolver"
            or not isinstance(row, Mapping)
            or row.get("status") != "quarantined"
            or row.get("source_sha256") != item.get("source_sha256")
            or row.get("guide_sha256") != item.get("guide_sha256")
            or row.get("failure_diagnostic") != diagnostic
            or row.get("link_metadata") != item.get("link_metadata")
        ):
            raise PromotionError("processor link metadata outcome is not bound to its quarantined checkpoint row")
        try:
            helper.validate_link_metadata(item["link_metadata"], identity, registered)
        except (ValueError, TypeError) as exc:
            raise PromotionError("processor link metadata provenance is invalid") from exc
        try:
            projection = composer.worker_contract_projection(dict(item))
        except (AttributeError, TypeError, ValueError) as exc:
            raise PromotionError("processor resolver contract diagnostic is invalid") from exc
        if not isinstance(projection, Mapping) or not projection:
            raise PromotionError("processor resolver outcome has no trusted contract diagnostic projection")
        projected = {
            "api_key": {"provider": "data.go.kr", "id": identity},
            "worker_status": item.get("status"),
            "source_sha256": item.get("source_sha256"),
            "guide_sha256": item.get("guide_sha256"),
            "worker_outcome_sha256": projection.get("worker_outcome_sha256"),
            "detail_status": (
                "verified" if "contract_failure" in projection else "legacy_detail_unknown"
            ),
            "next_action": projection.get("next_action"),
        }
        if "contract_failure" in projection:
            projected["contract_failure"] = copy.deepcopy(projection["contract_failure"])
        elif projection.get("contract_failure_status") != "legacy_detail_unknown":
            raise PromotionError("processor legacy resolver diagnostic projection is invalid")
        contract_diagnostics.append(projected)
        seen.add(identity)
    if {str(row.get("id") or "") for row in metadata_records if isinstance(row, Mapping)} != seen:
        raise PromotionError("processor checkpoint and enrichment link metadata identities differ")
    return sorted(
        contract_diagnostics,
        key=lambda row: (str(row["api_key"]["provider"]), str(row["api_key"]["id"])),
    )


CONTRACT_DIAGNOSTIC_PROJECTION_FIELDS = frozenset({
    "worker_outcome_sha256", "contract_failure", "contract_failure_status", "next_action",
})


def _terminate_and_reap_processor_composer_read(process: subprocess.Popen[bytes]) -> None:
    """Stop a bounded local identity read and deterministically reap it."""
    if process.poll() is not None:
        process.wait()
        return
    try:
        process.terminate()
    except OSError:
        pass
    try:
        process.wait(timeout=PROCESSOR_COMPOSER_TERMINATE_GRACE_SECONDS)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        process.kill()
    except OSError:
        pass
    process.wait()


def processor_composer_source_identity(
    root: pathlib.Path,
    producer_head_sha: str,
) -> dict[str, Any] | None:
    """Hash one bounded local composer blob from an authenticated B source commit."""
    if not re.fullmatch(r"[a-f0-9]{40}", producer_head_sha):
        return None
    composer_path = PROCESSOR_COMPOSITION_INPUTS["composer"]
    argv = ("git", "--no-pager", "show", f"{producer_head_sha}:{composer_path}")
    print(f"+ [{root}] {shlex.join(argv)}", flush=True)
    environment = dict(os.environ)
    environment.update({
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
    })
    deadline = time.monotonic() + PROCESSOR_COMPOSER_READ_TIMEOUT_SECONDS
    process: subprocess.Popen[bytes] | None = None
    selector: selectors.BaseSelector | None = None
    stdout = None
    stderr = None
    try:
        try:
            process = subprocess.Popen(
                argv,
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
                env=environment,
            )
        except OSError:
            # Missing local producer history can never grant the historical
            # encoding. The complete current projection remains mandatory.
            return None

        stdout = process.stdout
        stderr = process.stderr
        if stdout is None or stderr is None:
            return None
        selector = selectors.DefaultSelector()
        digest = hashlib.sha256()
        counts = {"stdout": 0, "stderr": 0}
        streams = {
            stdout: ("stdout", MAX_PROCESSOR_COMPOSER_BYTES),
            stderr: ("stderr", MAX_PROCESSOR_COMPOSER_STDERR_BYTES),
        }
        for stream in streams:
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            for key, _events in selector.select(min(remaining, 0.25)):
                stream = key.fileobj
                label, maximum_bytes = streams[stream]
                read_size = min(65536, maximum_bytes + 1 - counts[label])
                if read_size < 1:
                    return None
                try:
                    chunk = os.read(stream.fileno(), read_size)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(stream)
                    continue
                counts[label] += len(chunk)
                if counts[label] > maximum_bytes:
                    return None
                if label == "stdout":
                    digest.update(chunk)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            returncode = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            return None
        if returncode != 0:
            return None
        return {"bytes": counts["stdout"], "sha256": digest.hexdigest()}
    except (OSError, ValueError):
        return None
    finally:
        try:
            if process is not None:
                if process.poll() is None:
                    _terminate_and_reap_processor_composer_read(process)
                else:
                    process.wait()
        finally:
            try:
                if selector is not None:
                    selector.close()
            finally:
                try:
                    if stdout is not None:
                        stdout.close()
                finally:
                    if stderr is not None:
                        stderr.close()


def authenticate_contract_diagnostic_encoding(
    composition_receipt: Mapping[str, Any],
    producer_composer: Mapping[str, Any] | None,
) -> str:
    """Bind the historical/current row encoding to the native composer source."""
    if producer_composer is None:
        return "projected"
    input_digests = composition_receipt.get("input_digests")
    receipt_composer = input_digests.get("composer") if isinstance(input_digests, Mapping) else None
    if (
        not isinstance(receipt_composer, Mapping)
        or isinstance(receipt_composer.get("bytes"), bool)
        or not isinstance(receipt_composer.get("bytes"), int)
        or receipt_composer.get("bytes") < 1
        or not isinstance(receipt_composer.get("sha256"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", receipt_composer["sha256"])
        or dict(receipt_composer) != dict(producer_composer)
    ):
        raise PromotionError("composition receipt composer identity differs from its authenticated producer source")
    return "historical" if dict(receipt_composer) == HISTORICAL_LINK_CONTRACT_COMPOSER else "projected"


def validate_processor_contract_diagnostic_outputs(
    bundle_dir: pathlib.Path,
    contract_diagnostics: Sequence[Mapping[str, Any]],
    *,
    encoding: str = "projected",
) -> None:
    """Authenticate the composer's complete per-subject diagnostic projection."""
    if encoding not in {"historical", "projected"}:
        raise PromotionError("processor contract diagnostic output encoding is unsupported")
    if len(contract_diagnostics) > 128:
        raise PromotionError("processor contract diagnostic projection exceeds its bounded subject limit")

    def identity(row: Mapping[str, Any], label: str) -> tuple[str, str]:
        api_key = row.get("api_key")
        provider = api_key.get("provider") if isinstance(api_key, Mapping) else None
        api_id = api_key.get("id") if isinstance(api_key, Mapping) else None
        if provider != "data.go.kr" or not isinstance(api_id, str) or not api_id:
            raise PromotionError(f"processor {label} has an invalid contract diagnostic identity")
        return provider, api_id

    expected: dict[tuple[str, str], Mapping[str, Any]] = {}
    for row in contract_diagnostics:
        if not isinstance(row, Mapping):
            raise PromotionError("processor contract diagnostic projection contains a non-object row")
        key = identity(row, "admitted outcome")
        if key in expected:
            raise PromotionError("processor contract diagnostic projection contains duplicate identities")
        expected[key] = row

    try:
        semantic_diff = load_object(bundle_dir / "semantic-diff.json")
        regeneration_queue = load_object(bundle_dir / "regeneration-queue.json")
        quarantine = load_object(bundle_dir / "quarantine.json")
    except PromotionError as exc:
        raise PromotionError("processor contract diagnostic composition outputs are unavailable") from exc
    decisions = semantic_diff.get("api_decisions") if isinstance(semantic_diff, Mapping) else None
    queue_rows = regeneration_queue.get("items") if isinstance(regeneration_queue, Mapping) else None
    quarantine_rows = quarantine.get("items") if isinstance(quarantine, Mapping) else None
    if not isinstance(decisions, list) or not isinstance(queue_rows, list) or not isinstance(quarantine_rows, list):
        raise PromotionError("processor contract diagnostic composition outputs are malformed")

    def indexed(rows: Sequence[Any], label: str) -> dict[tuple[str, str], Mapping[str, Any]]:
        result: dict[tuple[str, str], Mapping[str, Any]] = {}
        for row in rows:
            if not isinstance(row, Mapping):
                raise PromotionError(f"processor {label} contains a non-object row")
            key = identity(row, label)
            if key in result:
                raise PromotionError(f"processor {label} contains duplicate identities")
            result[key] = row
        return result

    decision_by_key = indexed(decisions, "semantic decision")
    queue_by_key = indexed(queue_rows, "regeneration queue")
    quarantine_by_key = indexed(quarantine_rows, "quarantine")

    def supplied_projection(row: Mapping[str, Any]) -> dict[str, Any]:
        return {name: row[name] for name in CONTRACT_DIAGNOSTIC_PROJECTION_FIELDS if name in row}

    for label, rows in (
        ("semantic decision", decision_by_key),
        ("regeneration queue", queue_by_key),
        ("quarantine", quarantine_by_key),
    ):
        unrelated = [key for key, row in rows.items() if supplied_projection(row) and key not in expected]
        if unrelated:
            raise PromotionError(f"processor {label} contains an unrelated contract diagnostic projection")

    for key, expected_row in expected.items():
        modern = expected_row.get("detail_status") == "verified"
        if encoding == "historical" and modern:
            raise PromotionError("historical composer cannot carry a modern contract diagnostic")
        shared: dict[str, Any] = {
            "worker_outcome_sha256": expected_row.get("worker_outcome_sha256"),
            "next_action": expected_row.get("next_action"),
        }
        if modern:
            contract_failure = expected_row.get("contract_failure")
            if not isinstance(contract_failure, Mapping):
                raise PromotionError("processor admitted contract diagnostic has no validated detail")
            shared["contract_failure"] = contract_failure
            required_evidence = contract_failure.get("unresolved_requirements")
        elif expected_row.get("detail_status") == "legacy_detail_unknown":
            shared["contract_failure_status"] = "legacy_detail_unknown"
            required_evidence = []
        else:
            raise PromotionError("processor admitted contract diagnostic has an invalid detail status")
        if not isinstance(required_evidence, list):
            raise PromotionError("processor admitted contract diagnostic has invalid required evidence")

        decision = decision_by_key.get(key)
        queue_row = queue_by_key.get(key)
        quarantine_row = quarantine_by_key.get(key)
        if encoding == "historical":
            shared = {}
            required_evidence = HISTORICAL_LINK_CONTRACT_REQUIRED_EVIDENCE
        worker_status = expected_row.get("worker_status")
        expected_disposition = "retain_worker_pending" if worker_status == "retry" else "quarantine"
        expected_reason = "worker_detail_retry" if worker_status == "retry" else "worker_detail_quarantined"
        if (
            worker_status not in {"retry", "quarantined"}
            or not isinstance(decision, Mapping)
            or decision.get("disposition") != expected_disposition
            or decision.get("worker_outcome_status") != worker_status
            or decision.get("worker_source_sha256") != expected_row.get("source_sha256")
            or decision.get("worker_guide_sha256") != expected_row.get("guide_sha256")
            or supplied_projection(decision) != shared
            or not isinstance(queue_row, Mapping)
            or queue_row.get("reason_codes") != [expected_reason]
            or queue_row.get("required_evidence") != required_evidence
            or supplied_projection(queue_row) != shared
        ):
            raise PromotionError("processor contract diagnostic differs from its semantic decision or queue projection")
        if worker_status == "quarantined":
            if (
                not isinstance(quarantine_row, Mapping)
                or quarantine_row.get("reason_codes") != [expected_reason]
                or quarantine_row.get("record_state") not in {"baseline_retained", "candidate_excluded"}
                or supplied_projection(quarantine_row) != shared
            ):
                raise PromotionError("processor contract diagnostic differs from its quarantine projection")
        elif quarantine_row is not None:
            raise PromotionError("processor retry contract diagnostic was incorrectly projected as quarantined")

    expected_keys = set(expected) if encoding == "projected" else set()
    projected_decisions = {key for key, row in decision_by_key.items() if supplied_projection(row)}
    projected_queue = {key for key, row in queue_by_key.items() if supplied_projection(row)}
    projected_quarantine = {key for key, row in quarantine_by_key.items() if supplied_projection(row)}
    expected_quarantine = {
        key for key, row in expected.items() if row.get("worker_status") == "quarantined"
    } if encoding == "projected" else set()
    if projected_decisions != expected_keys or projected_queue != expected_keys or projected_quarantine != expected_quarantine:
        raise PromotionError("processor contract diagnostic composition coverage is incomplete")


def processor_seoul_unchanged_baseline_rows(
    bundle_dir: pathlib.Path,
    composed_rows: list[Any],
    *,
    composition_baseline_sha256: str,
    composition_baseline_bytes: int | None,
    canonical_context: Mapping[str, Any] | None,
    allow_terminal_noop: bool,
) -> tuple[list[Any], str]:
    """Return rows backed by the exact C composition baseline or safe no-op output."""
    if not isinstance(composition_baseline_sha256, str) or not re.fullmatch(
        r"[a-f0-9]{64}", composition_baseline_sha256,
    ):
        raise PromotionError("processor Seoul unchanged decision lacks a resolved composition-baseline digest")
    if composition_baseline_bytes is not None and (
        type(composition_baseline_bytes) is not int or composition_baseline_bytes < 1
    ):
        raise PromotionError("processor Seoul unchanged decision has an invalid composition-baseline size")
    composed_path = bundle_dir / "composed-candidate.registry.json"
    composed_sha256 = file_sha256(composed_path)
    composed_size = composed_path.stat().st_size
    if (
        composed_sha256 == composition_baseline_sha256
        and (composition_baseline_bytes is None or composed_size == composition_baseline_bytes)
    ):
        return composed_rows, "generation-baseline"
    if not isinstance(canonical_context, Mapping):
        raise PromotionError("processor Seoul unchanged decision has no caller-authenticated composition baseline")
    identity = canonical_context.get("identity")
    rows = canonical_context.get("rows")
    if not isinstance(identity, Mapping) or not isinstance(rows, list) or not rows:
        raise PromotionError("processor Seoul unchanged decision canonical context is malformed")
    current_sha = identity.get("registry_sha256")
    current_size = identity.get("registry_bytes")
    if type(current_size) is not int or current_size < 1:
        raise PromotionError("processor Seoul unchanged decision canonical size is invalid")
    if current_sha == composition_baseline_sha256:
        if composition_baseline_bytes is not None and current_size != composition_baseline_bytes:
            raise PromotionError("processor Seoul unchanged decision canonical baseline size differs")
        return rows, "authenticated-composition-baseline"
    if (
        allow_terminal_noop
        and current_sha == composed_sha256
        and current_size == composed_size
    ):
        return rows, "terminal-already-canonical-noop"
    raise PromotionError("processor Seoul unchanged decision differs from authenticated composition-baseline bytes")


def validate_processor_seoul_declaration(
    checkpoint: Mapping[str, Any],
    bundle_dir: pathlib.Path,
    evidence: Mapping[str, Any],
    *,
    root: pathlib.Path,
    composition_baseline_sha256: str | None,
    composition_baseline_bytes: int | None,
    canonical_context: Mapping[str, Any] | None,
    allow_terminal_noop: bool = False,
) -> None:
    """Revalidate a successful pinned declaration against the trusted source and C outputs."""
    try:
        composer = load_module(
            root / "scripts/compose-upstream-catalogue-candidate.py",
            "processor_catalogue_composer_for_declaration_validation",
        )
    except (OSError, PromotionError) as exc:
        raise PromotionError("trusted processor composer is unavailable for declaration validation") from exc
    declaration = getattr(composer, "SEOUL_OPERATION_DECLARATION", None)
    declaration_id = getattr(declaration, "DECLARATION_ID", None)
    if not isinstance(declaration_id, str) or not declaration_id:
        raise PromotionError("trusted Seoul operation declaration validator is unavailable")
    target_id = str(declaration.DECLARATION["subject"]["portal_dataset_id"])
    records = evidence.get("records")
    if not isinstance(records, list):
        raise PromotionError("processor enrichment records are invalid for declaration validation")

    def declared_operations(row: Any) -> list[Mapping[str, Any]]:
        if not isinstance(row, Mapping) or not isinstance(row.get("operations"), list):
            return []
        result = []
        for operation in row["operations"]:
            source = operation.get("source") if isinstance(operation, Mapping) else None
            raw = source.get("raw") if isinstance(source, Mapping) else None
            if isinstance(raw, Mapping) and raw.get("operation_declaration_id") is not None:
                result.append(operation)
        return result

    declared_records: list[Mapping[str, Any]] = []
    target_records: list[Mapping[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            raise PromotionError("processor enrichment record is invalid for declaration validation")
        api_key = record.get("api_key")
        identity = str(api_key.get("id") or "") if isinstance(api_key, Mapping) else ""
        if identity == target_id:
            target_records.append(record)
        if record.get("declaration_provenance") is not None or declared_operations(record):
            if identity != target_id:
                raise PromotionError("processor declaration provenance is bound to the wrong API identity")
            declared_records.append(record)

    checkpoint_details = checkpoint.get("detail_records")
    if not isinstance(checkpoint_details, list):
        raise PromotionError("processor checkpoint detail records are invalid for declaration validation")
    target_success = [
        item for item in checkpoint_details
        if isinstance(item, Mapping) and str(item.get("id") or "") == target_id and item.get("status") == "enriched"
    ]
    if len(target_success) > 1:
        raise PromotionError("processor checkpoint has duplicate successful Seoul declaration rows")
    if target_success and (len(target_records) != 1 or len(declared_records) != 1):
        raise PromotionError("successful Seoul declaration row was downgraded or lost its declaration evidence")
    if target_records and not declared_records:
        raise PromotionError("successful Seoul enrichment record is missing its pinned declaration provenance")
    if declared_records and (len(declared_records) != 1 or target_records != declared_records):
        raise PromotionError("processor Seoul declaration evidence is duplicated or inconsistent")
    if not declared_records:
        return

    record = declared_records[0]
    if len(declared_operations(record)) != 1 or record.get("declaration_provenance") is None:
        raise PromotionError("processor Seoul declaration operation or provenance is missing")
    record_op = declared_operations(record)[0]
    try:
        # The compact source-controlled snapshot is extracted from the exact
        # authenticated 0085 payload and pinned by both declaration and helper.
        # It remains independent of current canonical bytes and works in the
        # processor's intentional pointer-only checkout.
        historical_snapshot = declaration.load_historical_subject_snapshot(root)
        pinned_source_row = copy.deepcopy(dict(historical_snapshot["subject_row"]))
        declaration.validate_subject_row(pinned_source_row)
    except (AttributeError, OSError, TypeError, ValueError) as exc:
        raise PromotionError("processor Seoul historical subject snapshot is unavailable or invalid") from exc
    composed_path = bundle_dir / "composed-candidate.registry.json"
    ready_path = bundle_dir / "ready-scope.registry.json"
    try:
        composed_rows = load_json_value(composed_path)
        ready_rows = load_json_value(ready_path)
    except PromotionError as exc:
        raise PromotionError("processor composed outputs are unavailable for declaration validation") from exc
    if not isinstance(composed_rows, list) or not isinstance(ready_rows, list):
        raise PromotionError("processor composed outputs are invalid for declaration validation")

    def find_unique_target(rows: list[Any], label: str) -> Mapping[str, Any]:
        matches = [
            row for row in rows
            if isinstance(row, Mapping) and str(row.get("id") or "") == target_id
            and row.get("provider") == "data.go.kr"
        ]
        if len(matches) != 1:
            raise PromotionError(f"processor {label} does not contain one exact Seoul declaration row")
        return matches[0]

    composed_row = find_unique_target(composed_rows, "composed candidate")
    ready_matches = [
        row for row in ready_rows
        if isinstance(row, Mapping) and str(row.get("id") or "") == target_id
        and row.get("provider") == "data.go.kr"
    ]
    if len(ready_matches) > 1:
        raise PromotionError("processor ready scope contains duplicate Seoul declaration rows")
    # Rebuild the only permitted output transform from the independently
    # authenticated committed source row. This binds each final output's full
    # subject/source/UDDI and ordered operation list; neither output is used as
    # the authority for reconstructing the other's historical prefix.
    if record.get("api_key") != {"provider": "data.go.kr", "id": target_id}:
        raise PromotionError("processor Seoul declaration record identity differs from pinned subject")
    expected_row = composer.apply_enrichment_record(copy.deepcopy(pinned_source_row), dict(record))
    if dict(composed_row) != expected_row:
        raise PromotionError(
            "processor composed candidate full Seoul subject, source, guide, or ordered operation list differs from pinned declaration"
        )
    try:
        composition_receipt = load_object(bundle_dir / "composition-receipt.json")
        semantic_diff = load_object(bundle_dir / "semantic-diff.json")
    except PromotionError as exc:
        raise PromotionError("processor Seoul declaration disposition evidence is unavailable") from exc
    scope = composition_receipt.get("scope") if isinstance(composition_receipt, Mapping) else None
    decisions = semantic_diff.get("api_decisions") if isinstance(semantic_diff, Mapping) else None
    decision_matches = [
        item for item in decisions
        if isinstance(item, Mapping)
        and isinstance(item.get("api_key"), Mapping)
        and item["api_key"].get("provider") == "data.go.kr"
        and str(item["api_key"].get("id") or "") == target_id
    ] if isinstance(decisions, list) else []
    if not isinstance(scope, Mapping) or len(decision_matches) != 1:
        raise PromotionError("processor Seoul declaration disposition is missing or ambiguous")
    decision = decision_matches[0]
    disposition = decision.get("disposition")
    status = composition_receipt.get("status")
    if ready_matches:
        ready_row = ready_matches[0]
        if dict(ready_row) != expected_row:
            raise PromotionError(
                "processor ready scope full Seoul subject, source, guide, or ordered operation list differs from pinned declaration"
            )
        if disposition not in {"accept_new", "accept_changed", "retain_enrichment"}:
            raise PromotionError("processor ready Seoul declaration lacks an applied composition decision")
    else:
        # A source-pinned declaration can be present in composed output while
        # producing no ready-scope delta only when composition independently
        # records this API as unchanged. Pending, quarantined, and changed rows
        # must remain visible in the ready scope or fail closed.
        if disposition != "unchanged":
            raise PromotionError("processor omitted a changed or pending Seoul declaration from ready scope")
        baseline_rows, baseline_proof = processor_seoul_unchanged_baseline_rows(
            bundle_dir, composed_rows,
            composition_baseline_sha256=composition_baseline_sha256,
            composition_baseline_bytes=composition_baseline_bytes,
            canonical_context=canonical_context,
            allow_terminal_noop=allow_terminal_noop,
        )
        baseline_row = find_unique_target(baseline_rows, "authenticated generation baseline")
        try:
            baseline_semantics = composer.semantic_record_view(dict(baseline_row))
            expected_semantics = composer.semantic_record_view(dict(expected_row))
            baseline_record_sha256 = composer._record_hash(dict(baseline_row))
        except (AttributeError, TypeError, ValueError) as exc:
            raise PromotionError("processor Seoul unchanged baseline row cannot be semantically validated") from exc
        if baseline_semantics != expected_semantics:
            raise PromotionError("processor Seoul unchanged decision differs from its authenticated baseline row")
        if decision.get("composed_record_sha256") != baseline_record_sha256:
            raise PromotionError("processor Seoul unchanged decision does not bind the authenticated composed row")
        if (
            baseline_proof in {"generation-baseline", "authenticated-composition-baseline"}
            and decision.get("baseline_record_sha256") != baseline_record_sha256
        ):
            raise PromotionError("processor Seoul unchanged decision does not bind the authenticated baseline row")
        for field in ("retained_pending_api_keys", "quarantined_api_keys"):
            identities = scope.get(field)
            if not isinstance(identities, list) or any(
                isinstance(item, Mapping)
                and item.get("provider") == "data.go.kr"
                and str(item.get("id") or "") == target_id
                for item in identities
            ):
                raise PromotionError("processor omitted a pending Seoul declaration from ready scope")
        if status == "no_change":
            outcome = checkpoint.get("outcome")
            if (
                checkpoint.get("status") != "no-change"
                or ready_rows
                or not isinstance(outcome, Mapping)
                or outcome.get("composer_status") != "no_change"
                or outcome.get("pending_count") != 0
                or outcome.get("detail_retry_count") != 0
            ):
                raise PromotionError("processor Seoul no-change result does not prove an empty, complete ready scope")
        elif status != "ready_scoped" or checkpoint.get("status") != "ready":
            raise PromotionError("processor omitted Seoul declaration outside a scoped unchanged decision")

    # The original A artifact itself is not part of the processor bundle. Bind
    # the successful enrichment to the exact pinned local subject without
    # claiming full A-file membership, and accept only the recorded guide
    # transform plus the one declaration operation.
    original_row = copy.deepcopy(pinned_source_row)
    try:
        declaration.validate_enriched_record(original_row, record, root=root)
        generation_inputs = checkpoint.get("generation_inputs")
        candidate_sha256 = generation_inputs.get("candidate_sha256") if isinstance(generation_inputs, Mapping) else None
        provider_index = load_object(root / "data/provider-index.json")
        provider_index_sha256 = file_sha256(root / "data/provider-index.json")
        composition = load_object(bundle_dir / "composition-receipt.json")
        input_digests = composition.get("input_digests") if isinstance(composition, Mapping) else None
        if (
            not isinstance(candidate_sha256, str)
            or not isinstance(input_digests, Mapping)
            or not isinstance(input_digests.get("candidate"), Mapping)
            or input_digests["candidate"].get("sha256") != candidate_sha256
            or not isinstance(input_digests.get("provider_index"), Mapping)
            or input_digests["provider_index"].get("sha256") != provider_index_sha256
        ):
            raise PromotionError("processor declaration evidence is not bound to trusted candidate and provider inputs")
        schema = load_object(root / "schemas/datapan.specs.v1.schema.json")
        filtered_evidence = copy.deepcopy(dict(evidence))
        filtered_evidence["records"] = [copy.deepcopy(dict(record))]
        filtered_evidence.pop("worker_outcomes", None)
        validated = composer.validate_enrichment_evidence(
            filtered_evidence,
            candidate_by_key={("data.go.kr", target_id): original_row},
            baseline_by_key={},
            candidate_sha256=candidate_sha256,
            provider_index_sha256=provider_index_sha256,
            hosts=composer.registered_hosts(provider_index),
            registry_schema=schema,
        )
        validated_record = validated.get(("data.go.kr", target_id))
        if not isinstance(validated_record, Mapping) or validated_record.get("_binding_error"):
            raise PromotionError("processor Seoul declaration semantic binding was rejected")
        declaration.validate_declared_operation(original_row, record_op, root=root)
        composer.LINK_DETAIL_HELPERS.validate_link_metadata(
            record["declaration_provenance"]["page_resolver"],
            target_id,
            composer.registered_hosts(provider_index),
        )
        if target_success:
            row = target_success[0]
            if (
                row.get("source_sha256") != record.get("source_sha256")
                or row.get("guide_sha256") != record.get("guide_sha256")
            ):
                raise PromotionError("processor Seoul declaration differs from its successful checkpoint record")
    except PromotionError:
        raise
    except Exception as exc:
        raise PromotionError("processor Seoul declaration semantic binding is invalid") from exc


def validate_processor_seoul_bundle(
    checkpoint: Mapping[str, Any],
    bundle_dir: pathlib.Path,
    bundle: Mapping[str, Any],
    *,
    root: pathlib.Path,
    canonical_context: Mapping[str, Any] | None,
    allow_terminal_noop: bool,
) -> None:
    """Apply the Seoul semantic gate after producer lineage and bundle checks."""
    enrichment_path = bundle_dir / "upstream-catalogue-enrichment-evidence.json"
    if enrichment_path.is_file() and not enrichment_path.is_symlink():
        enrichment = load_object(enrichment_path)
        validate_processor_seoul_declaration(
            checkpoint, bundle_dir, enrichment, root=root,
            composition_baseline_sha256=bundle.get("composition_baseline_sha256"),
            composition_baseline_bytes=bundle.get("composition_baseline_bytes"),
            canonical_context=canonical_context,
            allow_terminal_noop=allow_terminal_noop,
        )
        return
    target_id = "15056854"
    detail_records = checkpoint.get("detail_records")
    if isinstance(detail_records, list) and any(
        isinstance(row, Mapping)
        and str(row.get("id") or "") == target_id
        and row.get("status") == "enriched"
        for row in detail_records
    ):
        raise PromotionError("successful Seoul declaration row is missing its enrichment evidence")


def validate_processor_bundle(
    checkpoint: Mapping[str, Any],
    bundle_dir: pathlib.Path,
    composition_schema: Mapping[str, Any],
    composition_helper: Any,
    *,
    root: pathlib.Path | None = None,
    producer_head_sha: str | None = None,
    canonical_context: Mapping[str, Any] | None = None,
    allow_terminal_noop: bool = False,
    defer_seoul_declaration: bool = False,
) -> dict[str, Any]:
    digests = checkpoint.get("output_digests")
    locator = checkpoint.get("output_artifact")
    if not isinstance(digests, list) or not isinstance(locator, dict):
        raise PromotionError("processor checkpoint is missing its output bundle inventory")
    names = [row.get("path") for row in digests if isinstance(row, dict)]
    processor_status = checkpoint.get("status")
    if processor_status in {"ready", "no-change"}:
        if names != list(REQUIRED_PROCESSOR_FILES):
            raise PromotionError("reviewable processor bundle inventory does not contain the exact ordered eight-file contract")
    elif processor_status in {"retry", "quarantined"}:
        if not names or len(names) != len(set(names)) or not set(names).issubset(set(REQUIRED_PROCESSOR_FILES)):
            raise PromotionError("non-candidate bundle inventory is empty, duplicated, or contains an unrecognized output")
    else:
        raise PromotionError(f"processor state is not a terminal no-candidate or reviewable status: {processor_status}")
    if hashlib.sha256(canonical_json(digests)).hexdigest() != locator.get("bundle_manifest_sha256"):
        raise PromotionError("processor output inventory digest differs from its final checkpoint")
    if locator.get("artifact_id") is None:
        raise PromotionError("processor artifact upload has not been bound to the durable checkpoint")
    for record in digests:
        path_name = record["path"]
        relative = pathlib.PurePosixPath(path_name)
        if relative.is_absolute() or ".." in relative.parts or "\\" in path_name:
            raise PromotionError("processor bundle contains an unsafe output path")
        path = bundle_dir / path_name
        if not path.is_file() or path.is_symlink():
            raise PromotionError(f"processor bundle is missing a digest-bound output: {path_name}")
        if (path.stat().st_size, file_sha256(path)) != (record["bytes"], record["sha256"]):
            raise PromotionError(f"processor output differs from its immutable bundle manifest: {path_name}")
    checkpoint_copy = load_object(bundle_dir / "upstream-catalogue-checkpoint-receipt.json")
    if checkpoint_copy.get("generation_id") != checkpoint.get("generation_id"):
        raise PromotionError("uploaded processor checkpoint belongs to another generation")
    unsigned_copy = dict(checkpoint_copy)
    claimed_copy_sha = unsigned_copy.pop("checkpoint_sha256", None)
    if claimed_copy_sha != hashlib.sha256(canonical_json(unsigned_copy)).hexdigest():
        raise PromotionError("uploaded processor checkpoint receipt digest is invalid")
    checkpoint_copy_locator = checkpoint_copy.get("output_artifact")
    if not isinstance(checkpoint_copy_locator, Mapping):
        raise PromotionError("uploaded processor checkpoint receipt has no output artifact locator")
    if checkpoint_copy_locator.get("artifact_id") is not None:
        raise PromotionError("uploaded processor checkpoint already has a bound artifact id")
    copied_expiry = parse_utc_timestamp(checkpoint_copy_locator.get("expires_at"), "uploaded processor artifact expiry")
    final_expiry = parse_utc_timestamp(locator.get("expires_at"), "durable processor artifact expiry")
    copied_heartbeat = parse_utc_timestamp(
        checkpoint_copy.get("last_heartbeat_at"), "uploaded processor checkpoint heartbeat",
    )
    final_heartbeat = parse_utc_timestamp(
        checkpoint.get("last_heartbeat_at"), "durable processor checkpoint heartbeat",
    )
    observation = checkpoint.get("last_observation")
    observed_at = parse_utc_timestamp(
        observation.get("observed_at") if isinstance(observation, Mapping) else checkpoint.get("observed_at"),
        "processor generation observation",
    )
    generation_start_value = checkpoint_copy.get("observed_at") or checkpoint.get("observed_at") or observed_at.isoformat()
    generation_started_at = parse_utc_timestamp(generation_start_value, "processor generation start")
    if copied_heartbeat < generation_started_at or copied_heartbeat > final_heartbeat:
        raise PromotionError("uploaded processor checkpoint heartbeat is outside the durable generation timeline")
    if copied_expiry <= observed_at or copied_expiry > final_expiry:
        raise PromotionError("uploaded checkpoint expiry is not a valid pre-upload timestamp for the final artifact")
    uploaded_normalized = copy.deepcopy(checkpoint_copy)
    durable_normalized = copy.deepcopy(dict(checkpoint))
    uploaded_normalized.pop("checkpoint_sha256", None)
    durable_normalized.pop("checkpoint_sha256", None)
    # The producer changes only these delivery-owned fields after archiving:
    # Actions binds the artifact id/expiry, and an exact idle replay may bump
    # last_heartbeat_at. Every other checkpoint value remains immutable.
    for normalized in (uploaded_normalized, durable_normalized):
        normalized["last_heartbeat_at"] = None
        output_artifact = normalized.get("output_artifact")
        if isinstance(output_artifact, dict):
            output_artifact["artifact_id"] = None
            output_artifact["expires_at"] = None
    if uploaded_normalized != durable_normalized:
        raise PromotionError("uploaded processor checkpoint receipt differs from immutable durable generation state")
    contract_diagnostics: list[dict[str, Any]] = []
    if root is not None:
        # Keep schema and unresolved-link checks on every terminal processor
        # status. Only the Seoul unchanged-decision check needs the resolved
        # composition-baseline identity below.
        contract_diagnostics = validate_processor_link_metadata(
            checkpoint, bundle_dir, root=root, validate_seoul=False,
        )
    result = load_object(bundle_dir / "upstream-catalogue-processing-result.json")
    if result.get("generation_id") != checkpoint.get("generation_id") or result.get("status") != processor_status:
        raise PromotionError("uploaded processor result does not confirm the exact terminal generation state")
    observation = checkpoint.get("last_observation")
    locator_name = str(locator.get("name", ""))
    locator_processor_id = locator_name.removeprefix(PROCESSING_PREFIX)
    if (
        result.get("source_id") != checkpoint.get("source_id")
        or result.get("producer_run_id") != (observation.get("producer_run_id") if isinstance(observation, dict) else None)
        or result.get("processor_run_id") != locator_processor_id
        or result.get("processor_artifact_run_id") != locator.get("run_id")
        or result.get("processing_replay") is not False
        or result.get("candidate_available") is not (processor_status == "ready")
    ):
        raise PromotionError("uploaded processor result does not bind the checkpoint's exact source and run identities")
    outcome = checkpoint.get("outcome")
    if not isinstance(outcome, dict) or result.get("reason") != outcome.get("reason"):
        raise PromotionError("uploaded processor result reason differs from its durable checkpoint")
    if processor_status in {"retry", "quarantined"}:
        return {
            "status": processor_status,
            "generation_id": checkpoint["generation_id"],
            "reason": result.get("reason"),
            "contract_diagnostics": contract_diagnostics,
        }
    candidate_path = bundle_dir / "composed-candidate.registry.json"
    candidate_sha = file_sha256(candidate_path)
    receipt_path = bundle_dir / "composition-receipt.json"
    composition = load_object(receipt_path)
    generation_inputs = checkpoint.get("generation_inputs", {})
    original_baseline_sha = generation_inputs.get("baseline_sha256")
    derivation_value = generation_inputs.get("same_observation_derivation")
    composition_baseline_sha = original_baseline_sha
    if derivation_value is not None:
        derivation_helper = load_module(
            (root / "scripts/upstream_catalogue_derivation.py") if root is not None
            else pathlib.Path(__file__).with_name("upstream_catalogue_derivation.py"),
            "promotion_same_observation_derivation",
        )
        try:
            derivation_value = derivation_helper.validate_derivation_envelope(derivation_value)
        except (ValueError, TypeError) as exc:
            raise PromotionError("processor same-observation derivation envelope is invalid") from exc
        composition_baseline_sha = derivation_value["composition_baseline"]["registry_sha256"]
        composition_baseline_bytes = derivation_value["composition_baseline"]["registry_bytes"]
        if (
            derivation_value["original_observation"]["original_baseline_sha256"] != original_baseline_sha
            or derivation_value["original_observation"]["candidate_sha256"] != generation_inputs.get("candidate_sha256")
        ):
            raise PromotionError("processor derivation does not preserve its original source observation")
    else:
        composition_baseline_bytes = None
    baseline_sha = composition_baseline_sha
    producer_candidate_sha = generation_inputs.get("candidate_sha256")
    input_digests = composition.get("input_digests")
    if not isinstance(input_digests, Mapping):
        raise PromotionError("composition receipt lacks exact baseline and candidate input digests")
    for receipt_key, label, digest in (
        ("baseline", "original baseline", original_baseline_sha),
        ("candidate", "upstream candidate", producer_candidate_sha),
    ):
        observed = input_digests.get(receipt_key)
        if (
            not isinstance(digest, str)
            or not isinstance(observed, Mapping)
            or observed.get("sha256") != digest
        ):
            raise PromotionError(f"composition receipt is not bound to the exact {label} digest in processor state")
    composition_baseline_input = input_digests.get("composition_baseline")
    if derivation_value is not None:
        if (
            not isinstance(composition_baseline_input, Mapping)
            or composition_baseline_input.get("sha256") != composition_baseline_sha
            or composition_baseline_input.get("bytes") != composition_baseline_bytes
            or composition.get("same_observation_derivation") != derivation_value
        ):
            raise PromotionError("composition receipt does not bind the exact derivative baseline and lineage")
    elif isinstance(composition_baseline_input, Mapping):
        raw_size = composition_baseline_input.get("bytes")
        if (
            composition_baseline_input.get("sha256") != composition_baseline_sha
            or isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 1
        ):
            raise PromotionError("composition receipt has an invalid exact composition-baseline size")
        composition_baseline_bytes = raw_size
    else:
        baseline_input = input_digests.get("baseline")
        raw_size = baseline_input.get("bytes") if isinstance(baseline_input, Mapping) else None
        if (
            not isinstance(baseline_input, Mapping)
            or baseline_input.get("sha256") != composition_baseline_sha
            or isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 1
        ):
            raise PromotionError("composition receipt has no exact composition-baseline size")
        composition_baseline_bytes = raw_size
    expected_composition_status = "ready_scoped" if processor_status == "ready" else "no_change"
    try:
        composition_helper.validate_composition(
            composition, bundle_dir, composition_schema, candidate_sha,
            expected_status=expected_composition_status,
        )
    except Exception as exc:
        raise PromotionError(f"composer did not admit a valid {expected_composition_status} candidate receipt") from exc
    diagnostic_encoding = "projected"
    if contract_diagnostics and root is not None and producer_head_sha is not None:
        producer_composer = processor_composer_source_identity(root, producer_head_sha)
        diagnostic_encoding = authenticate_contract_diagnostic_encoding(composition, producer_composer)
    if root is not None or contract_diagnostics:
        validate_processor_contract_diagnostic_outputs(
            bundle_dir, contract_diagnostics, encoding=diagnostic_encoding,
        )
    outcome = checkpoint.get("outcome", {})
    if processor_status == "no-change":
        if candidate_sha != composition_baseline_sha or outcome.get("composer_status") != "no_change" or int(outcome.get("pending_count", -1)) != 0 or int(outcome.get("detail_retry_count", -1)) != 0:
            raise PromotionError("no-change processor proof does not bind an unchanged candidate with zero pending work")
    result = {
        "status": processor_status,
        "registry_path": "data/data-go-kr.registry.json",
        "registry_bytes": candidate_path.stat().st_size,
        "registry_sha256": candidate_sha,
        # Preserve the legacy field for existing callers, while carrying the
        # two source identities separately through the C validation path.
        "baseline_sha256": composition_baseline_sha,
        "composition_baseline_sha256": composition_baseline_sha,
        "composition_baseline_bytes": composition_baseline_bytes,
        "original_baseline_sha256": original_baseline_sha,
        "producer_candidate_sha256": producer_candidate_sha,
        "composition_receipt": composition,
        "composition_receipt_path": str(receipt_path.resolve()),
        "composition_receipt_sha256": file_sha256(receipt_path),
        "composition_outputs_dir": str(bundle_dir.resolve()),
        "contract_diagnostics": contract_diagnostics,
    }
    if root is not None and not defer_seoul_declaration:
        validate_processor_seoul_bundle(
            checkpoint, bundle_dir, result, root=root,
            canonical_context=canonical_context,
            allow_terminal_noop=allow_terminal_noop,
        )
    return result



def terminal_generation_record(
    checkpoint: Mapping[str, Any], *, status: str, reason_code: str | None,
    screened: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project bounded source and artifact identities for one screened B generation."""
    locator = checkpoint.get("output_artifact") if isinstance(checkpoint.get("output_artifact"), Mapping) else {}
    name_match = re.fullmatch(
        r"upstream-catalogue-processing-([0-9]{6,20})-([1-9][0-9]*)",
        str(locator.get("name", "")),
    )
    run_id = str(locator.get("run_id", ""))
    run_attempt = int(name_match.group(2)) if name_match and name_match.group(1) == run_id else None
    screened_run = screened.get("run") if isinstance(screened, Mapping) and isinstance(screened.get("run"), Mapping) else {}
    bundle = screened.get("bundle") if isinstance(screened, Mapping) and isinstance(screened.get("bundle"), Mapping) else {}
    observation = checkpoint.get("last_observation") if isinstance(checkpoint.get("last_observation"), Mapping) else {}
    outcome = checkpoint.get("outcome") if isinstance(checkpoint.get("outcome"), Mapping) else {}
    producer = {
        "run_id": run_id if re.fullmatch(r"[0-9]{6,20}", run_id) else None,
        "run_attempt": run_attempt,
        "head_sha": screened_run.get("head_sha") if re.fullmatch(r"[a-f0-9]{40}", str(screened_run.get("head_sha", ""))) else None,
        "artifact_id": str(locator.get("artifact_id")) if re.fullmatch(r"[0-9]{1,20}", str(locator.get("artifact_id", ""))) else None,
        "artifact_name": locator.get("name") if isinstance(locator.get("name"), str) else None,
        "artifact_expires_at": locator.get("expires_at") if isinstance(locator.get("expires_at"), str) else None,
        "bundle_manifest_sha256": locator.get("bundle_manifest_sha256") if re.fullmatch(r"[a-f0-9]{64}", str(locator.get("bundle_manifest_sha256", ""))) else None,
    }
    composition = None
    if isinstance(bundle, Mapping):
        registry_path = bundle.get("registry_path")
        registry_bytes = bundle.get("registry_bytes")
        registry_sha = bundle.get("registry_sha256")
        if (
            isinstance(registry_path, str)
            and type(registry_bytes) is int and registry_bytes > 0
            and isinstance(registry_sha, str) and re.fullmatch(r"[a-f0-9]{64}", registry_sha)
        ):
            composition = {
                "baseline_sha256": bundle.get("composition_baseline_sha256", bundle.get("baseline_sha256")),
                "registry_path": registry_path,
                "registry_bytes": registry_bytes,
                "registry_sha256": registry_sha,
                "composition_receipt_sha256": bundle.get("composition_receipt_sha256"),
            }
            for key in ("baseline_sha256", "composition_receipt_sha256"):
                value = composition.get(key)
                if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
                    composition[key] = None
    checkpoint_observation = None
    if isinstance(observation, Mapping):
        observed_at = observation.get("observed_at")
        producer_run_id = observation.get("producer_run_id")
        refresh_sha = observation.get("refresh_evidence_sha256")
        collection_status = observation.get("collection_status")
        execution_mode = observation.get("execution_mode")
        if (
            isinstance(observed_at, str)
            and isinstance(producer_run_id, str)
            and collection_status in {"success", "failure", "missing"}
            and execution_mode in {"live", "fixture"}
        ):
            checkpoint_observation = {
                "observed_at": observed_at,
                "producer_run_id": producer_run_id,
                "refresh_evidence_sha256": refresh_sha if refresh_sha is None or re.fullmatch(r"[a-f0-9]{64}", str(refresh_sha)) else None,
                "collection_status": collection_status,
                "execution_mode": execution_mode,
                "claim": "checkpoint_reported_last_observation",
            }
    def optional_count(key: str) -> int | None:
        value = outcome.get(key)
        return value if type(value) is int and value >= 0 else None
    safe_reason = reason_code if isinstance(reason_code, str) and re.fullmatch(r"[a-z0-9_]{1,96}", reason_code) else None
    return {
        "generation_id": checkpoint.get("generation_id") if re.fullmatch(r"[a-f0-9]{64}", str(checkpoint.get("generation_id", ""))) else None,
        "checkpoint_sha256": checkpoint.get("checkpoint_sha256") if re.fullmatch(r"[a-f0-9]{64}", str(checkpoint.get("checkpoint_sha256", ""))) else None,
        "source_id": checkpoint.get("source_id") if isinstance(checkpoint.get("source_id"), str) else None,
        "source_scope": checkpoint.get("source_scope") if isinstance(checkpoint.get("source_scope"), str) else None,
        "status": status,
        "reason_code": safe_reason,
        "producer": producer,
        "checkpoint_observation": checkpoint_observation,
        "checkpoint_observation_count": (
            checkpoint.get("observation_count")
            if type(checkpoint.get("observation_count")) is int and checkpoint.get("observation_count") >= 1
            else None
        ),
        "generation_baseline_sha256": (
            checkpoint.get("generation_inputs", {}).get("baseline_sha256")
            if isinstance(checkpoint.get("generation_inputs"), Mapping)
            and re.fullmatch(r"[a-f0-9]{64}", str(checkpoint.get("generation_inputs", {}).get("baseline_sha256", "")))
            else None
        ),
        "checkpoint_derivation_sha256": (
            hashlib.sha256(canonical_json(checkpoint.get("generation_inputs", {}).get("same_observation_derivation"))).hexdigest()
            if isinstance(checkpoint.get("generation_inputs"), Mapping)
            and isinstance(checkpoint.get("generation_inputs", {}).get("same_observation_derivation"), Mapping)
            else None
        ),
        "composition": composition,
        "pending_count": optional_count("pending_count"),
        "detail_retry_count": optional_count("detail_retry_count"),
        "detail_unattempted_count": optional_count("detail_unattempted_count"),
    }



def registry_sha_from_worktree(root: pathlib.Path) -> tuple[int, str]:
    path = root / "data/data-go-kr.registry.json"
    return registry_sha_from_path(path)


def registry_sha_from_path(path: pathlib.Path) -> tuple[int, str]:
    data = path.read_bytes()
    if data.startswith((b"version https://huggingface.co/datasets/StatPan/datapan-registry/spec/v1", b"version https://git-lfs.github.com/spec/v1")):
        raise PromotionError("baseline registry did not materialize from its declared immutable source")
    try:
        value = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PromotionError("baseline registry is not valid JSON") from exc
    if not isinstance(value, list) or not value:
        raise PromotionError("baseline registry is not a nonempty canonical array")
    return len(data), hashlib.sha256(data).hexdigest()


def authenticated_current_canonical_registry(
    root: pathlib.Path,
    expected_main_sha: str,
) -> dict[str, Any]:
    """Authenticate the current canonical bytes against the pinned main manifest."""
    if not re.fullmatch(r"[a-f0-9]{40}", expected_main_sha):
        raise PromotionError("current canonical registry check requires a full pinned main SHA")
    local_head = command(("git", "rev-parse", "HEAD"), root).stdout.strip()
    if local_head != expected_main_sha:
        raise PromotionError("stale_base: candidate checkout is not pinned to the expected main commit")
    def verify_remote_main() -> None:
        remote_main = command(("git", "ls-remote", "--heads", "origin", "refs/heads/main"), root)
        main_rows = [
            line.split("\t", 1)[0]
            for line in remote_main.stdout.splitlines()
            if line.endswith("\trefs/heads/main")
        ]
        if main_rows != [expected_main_sha]:
            raise PromotionError("stale_base: main changed after the upstream observation; request a fresh catalogue observation")

    verify_remote_main()

    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise PromotionError("pinned release manifest is not a regular working-tree file")
    working_manifest_bytes = manifest_path.read_bytes()
    committed_manifest_bytes = command(
        ("git", "show", f"{expected_main_sha}:manifest.json"), root,
    ).stdout.encode("utf-8")
    if working_manifest_bytes != committed_manifest_bytes:
        raise PromotionError("release manifest working bytes do not match the pinned main commit")
    try:
        manifest = json.loads(committed_manifest_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PromotionError("pinned release manifest is not valid JSON") from exc
    if not isinstance(manifest, Mapping):
        raise PromotionError("pinned release manifest must be a JSON object")
    registry_path = manifest.get("source_registry")
    if not isinstance(registry_path, str) or not registry_path:
        raise PromotionError("release manifest does not identify its canonical registry")
    relative = pathlib.PurePosixPath(registry_path)
    if relative.is_absolute() or ".." in relative.parts or "\\" in registry_path:
        raise PromotionError("release manifest canonical registry path is unsafe")
    registry_entries = [
        row for row in manifest.get("artifacts", [])
        if isinstance(row, Mapping)
        and row.get("path") == registry_path
        and row.get("kind") == "registry"
    ]
    if len(registry_entries) != 1:
        raise PromotionError("release manifest does not have one canonical registry artifact")
    entry = registry_entries[0]
    expected_bytes = entry.get("bytes")
    expected_sha = entry.get("sha256")
    if (
        type(expected_bytes) is not int
        or expected_bytes < 1
        or not isinstance(expected_sha, str)
        or not re.fullmatch(r"[a-f0-9]{64}", expected_sha)
    ):
        raise PromotionError("release manifest canonical registry size or digest is invalid")
    committed_pointer = command(
        ("git", "show", f"{expected_main_sha}:{registry_path}"), root,
    ).stdout.encode("utf-8")
    if parse_git_lfs_pointer_identity(committed_pointer) != (expected_sha, expected_bytes):
        raise PromotionError("pinned Git LFS registry pointer does not match the main manifest")
    canonical_path = root / ".datapan/current-canonical" / pathlib.Path(*relative.parts)
    try:
        canonical_path.resolve(strict=False).relative_to(root.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise PromotionError("current canonical registry materialization path is outside the pinned checkout") from exc
    if canonical_path.is_symlink():
        raise PromotionError("current canonical registry materialization path is a symlink")
    if not canonical_path.exists():
        manifest_sha = hashlib.sha256(committed_manifest_bytes).hexdigest()
        command((
            sys.executable,
            str(root / "scripts/materialize-canonical-registry.py"),
            "--output", str(canonical_path),
        ), root)
    if not canonical_path.is_file() or canonical_path.is_symlink():
        raise PromotionError("current canonical registry materialization is not a regular file")
    actual_bytes, actual_sha = registry_sha_from_path(canonical_path)
    if (actual_bytes, actual_sha) != (expected_bytes, expected_sha):
        raise PromotionError("current canonical registry bytes do not match the pinned release manifest")
    verify_remote_main()
    return {
        "main_sha": expected_main_sha,
        "manifest_sha256": hashlib.sha256(committed_manifest_bytes).hexdigest(),
        "registry_path": registry_path,
        "registry_bytes": actual_bytes,
        "registry_sha256": actual_sha,
    }


def authenticated_current_canonical_context(
    root: pathlib.Path,
    expected_main_sha: str,
) -> dict[str, Any]:
    """Authenticate once, then pass the exact materialized bytes to C validators."""
    identity = authenticated_current_canonical_registry(root, expected_main_sha)
    registry_path = identity.get("registry_path")
    if not isinstance(registry_path, str) or not registry_path:
        raise PromotionError("authenticated current-canonical identity has no registry path")
    relative = pathlib.PurePosixPath(registry_path)
    if relative.is_absolute() or ".." in relative.parts or "\\" in registry_path:
        raise PromotionError("authenticated current-canonical identity has an unsafe registry path")
    canonical_path = root / ".datapan/current-canonical" / pathlib.Path(*relative.parts)
    try:
        canonical_path.resolve(strict=False).relative_to(root.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise PromotionError("authenticated current-canonical materialization escaped the trusted checkout") from exc
    if canonical_path.is_symlink() or not canonical_path.is_file():
        raise PromotionError("authenticated current-canonical materialization is not a regular file")
    raw = canonical_path.read_bytes()
    if (
        type(identity.get("registry_bytes")) is not int
        or identity.get("registry_bytes") < 1
        or len(raw) != identity.get("registry_bytes")
        or hashlib.sha256(raw).hexdigest() != identity.get("registry_sha256")
    ):
        raise PromotionError("authenticated current-canonical bytes changed after manifest verification")
    try:
        rows = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PromotionError("authenticated current-canonical bytes are not valid JSON") from exc
    if not isinstance(rows, list) or not rows:
        raise PromotionError("authenticated current-canonical bytes are not a nonempty registry array")
    return {"identity": identity, "rows": rows}


def validate_same_observation_derivation_for_c(
    root: pathlib.Path,
    state_root: pathlib.Path,
    checkpoint: Mapping[str, Any],
    bundle: Mapping[str, Any],
    journal: Mapping[str, Any] | None,
    journal_ref_sha: str | None,
    *,
    current_head_sha: str,
    canonical_identity: Mapping[str, Any],
    allow_terminal_noop: bool = False,
) -> None:
    """Recheck B's two-parent proof against the current durable C lineage.

    The composition baseline's historical manifest and current main's
    manifest are checked independently. This admits source-only main advances
    while requiring the canonical registry bytes to remain identical.
    """
    generation_inputs = checkpoint.get("generation_inputs")
    derivation_value = generation_inputs.get("same_observation_derivation") if isinstance(generation_inputs, Mapping) else None
    if derivation_value is None:
        return
    derivation_helper = load_module(root / "scripts/upstream_catalogue_derivation.py", "c_same_observation_derivation")
    try:
        envelope = derivation_helper.validate_derivation_envelope(derivation_value)
        if not isinstance(journal, Mapping) or not isinstance(journal_ref_sha, str):
            raise ValueError("current promotion journal snapshot is unavailable")
        pr_helper = load_canonical_update_pr(root)
        journal_schema = load_object(root / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json")
        pr_helper.validate_journal(journal, journal_schema)
        selected_row = derivation_helper.validate_readback_against_journal(
            envelope, journal, journal_ref_sha=journal_ref_sha,
            allow_monotonic_successor=True,
        )
        health_policy = load_object(root / "policy/upstream-catalogue-health.json")
        derivation_helper.authenticate_canonical_merge_ack(
            root, str(envelope["canonical_parent_readback"]["repository"]),
            selected_row, health_policy, now=dt.datetime.now(dt.timezone.utc),
        )
        composition = bundle.get("composition_receipt")
        if not isinstance(composition, Mapping) or composition.get("same_observation_derivation") != envelope:
            raise ValueError("composition receipt derivation differs from checkpoint")
        original = envelope["original_observation"]
        baseline = envelope["composition_baseline"]
        if (
            checkpoint.get("source_id") != original["source_id"]
            or checkpoint.get("source_scope") != original["source_scope"]
            or generation_inputs.get("baseline_sha256") != original["original_baseline_sha256"]
            or generation_inputs.get("candidate_sha256") != original["candidate_sha256"]
            or generation_inputs.get("policy_sha256") != original["source_policy_sha256"]
            or generation_inputs.get("adapter_revision") != original["provider_index_sha256"]
            or bundle.get("original_baseline_sha256") != original["original_baseline_sha256"]
            or bundle.get("baseline_sha256") != baseline["registry_sha256"]
        ):
            raise ValueError("derivation original observation or effective composition baseline differs")
        composition_baseline_matches_current = (
            (baseline["registry_path"], baseline["registry_bytes"], baseline["registry_sha256"])
            == (
                canonical_identity.get("registry_path"),
                canonical_identity.get("registry_bytes"),
                canonical_identity.get("registry_sha256"),
            )
        )
        composed_candidate_matches_current = (
            allow_terminal_noop and bundle_matches_current_canonical(bundle, canonical_identity)
        )
        if not composition_baseline_matches_current and not composed_candidate_matches_current:
            raise ValueError("current canonical bytes match neither the effective baseline nor a terminal no-op output")
        if canonical_identity.get("main_sha") != current_head_sha:
            raise ValueError("current canonical identity is not pinned to checked-out main")

        # Bind the envelope's original baseline main and manifest to committed
        # Git objects. Current manifest may have advanced, but both must name
        # exactly the same materialized canonical registry.
        historical_manifest = command(
            ("git", "show", f"{baseline['main_sha']}:manifest.json"), root,
        ).stdout.encode("utf-8")
        if hashlib.sha256(historical_manifest).hexdigest() != baseline["manifest_sha256"]:
            raise ValueError("derivation baseline manifest is not the pinned historical commit")
        historical_value = json.loads(historical_manifest)
        if not isinstance(historical_value, Mapping) or historical_value.get("source_registry") != baseline["registry_path"]:
            raise ValueError("derivation baseline manifest names another canonical path")
        historical_entries = [
            row for row in historical_value.get("artifacts", [])
            if isinstance(row, Mapping) and row.get("kind") == "registry" and row.get("path") == baseline["registry_path"]
        ]
        if len(historical_entries) != 1 or (historical_entries[0].get("bytes"), historical_entries[0].get("sha256")) != (
            baseline["registry_bytes"], baseline["registry_sha256"],
        ):
            raise ValueError("derivation baseline manifest registry identity differs")
        pointer = command(("git", "show", f"{baseline['main_sha']}:{baseline['registry_path']}"), root).stdout.encode("utf-8")
        if parse_git_lfs_pointer_identity(pointer) != (baseline["registry_sha256"], baseline["registry_bytes"]):
            raise ValueError("derivation baseline LFS pointer differs")
        for ancestor, descendant in (
            (baseline["main_sha"], current_head_sha),
            (envelope["canonical_parent_readback"]["merge_sha"], baseline["main_sha"]),
            (envelope["canonical_parent_readback"]["merge_sha"], current_head_sha),
        ):
            result = command(("git", "merge-base", "--is-ancestor", ancestor, descendant), root,
                             allowed_returncodes=frozenset({0, 1}))
            if result.returncode != 0:
                raise ValueError("canonical merge or composition baseline is not in current main history")

        # Resolve both direct B parents from the durable state branch and
        # authenticate their original A subject using its admitted handoff.
        source_root = state_root / "sources" / "data_go_kr"
        index = load_object(source_root / "index.json")
        if index.get("schema_version") != PROCESSOR_SCHEMA or not isinstance(index.get("generations"), list):
            raise ValueError("processor state index is malformed")
        rows = {row.get("generation_id") for row in index["generations"] if isinstance(row, Mapping)}
        ledger = index.get("collector_handoff")
        handoff = load_module(root / "scripts/upstream_catalogue_handoff.py", "c_derivation_handoff")
        admitted = handoff.validate_ledger(ledger)["admitted_observations"] if isinstance(ledger, Mapping) else None
        if not isinstance(admitted, list):
            raise ValueError("original collector admission ledger is unavailable")

        def load_parent(reference: Mapping[str, Any]) -> dict[str, Any]:
            generation = str(reference["generation_id"])
            if generation not in rows:
                raise ValueError("derivation parent is missing from current state index")
            path = source_root / "generations" / f"{generation}.json"
            parent = verify_processor_checkpoint(load_object(path), root / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json")
            derivation_helper.validate_processor_parent_checkpoint(
                reference, parent, original_observation=original,
            )
            observations = parent.get("last_observation") if isinstance(parent.get("last_observation"), Mapping) else {}
            input_refs = parent.get("input_artifacts") if isinstance(parent.get("input_artifacts"), list) else []
            matches = [
                item for item in admitted
                if item.get("producer_run_id") == str(observations.get("producer_run_id") or "")
                and item.get("refresh_evidence_sha256") == observations.get("refresh_evidence_sha256")
                and any(
                    isinstance(ref, Mapping)
                    and str(ref.get("run_id")) == item["producer_run_id"]
                    and str(ref.get("artifact_id")) == item["artifact_id"]
                    and ref.get("evidence_sha256") == item["refresh_evidence_sha256"]
                    for ref in input_refs
                )
            ]
            if len(matches) != 1 or derivation_helper.original_observation_from_checkpoint(parent, matches[0]) != original:
                raise ValueError("derivation B parent is not admitted to the exact original A")
            return parent

        parents = [
            load_parent(envelope["resume_parent_processor"]),
            load_parent(envelope["canonical_parent_processor"]),
        ]
        parent_id_set = {
            envelope["resume_parent_processor"]["generation_id"],
            envelope["canonical_parent_processor"]["generation_id"],
        }

        indexed_generations = {
            row.get("generation_id") for row in index.get("generations", [])
            if isinstance(row, Mapping)
        }

        def load_lineage_checkpoint(generation_id: str) -> dict[str, Any]:
            if generation_id not in indexed_generations:
                raise ValueError("derivation parent is missing from current state index")
            path = source_root / "generations" / f"{generation_id}.json"
            return verify_processor_checkpoint(
                load_object(path), root / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json",
            )

        def admitted_observation_for(checkpoint: Mapping[str, Any]) -> Mapping[str, Any]:
            observations = checkpoint.get("last_observation") if isinstance(checkpoint.get("last_observation"), Mapping) else {}
            input_refs = checkpoint.get("input_artifacts") if isinstance(checkpoint.get("input_artifacts"), list) else []
            matches = [
                item for item in admitted
                if item.get("producer_run_id") == str(observations.get("producer_run_id") or "")
                and item.get("refresh_evidence_sha256") == observations.get("refresh_evidence_sha256")
                and any(
                    isinstance(ref, Mapping)
                    and str(ref.get("run_id")) == item["producer_run_id"]
                    and str(ref.get("artifact_id")) == item["artifact_id"]
                    and ref.get("evidence_sha256") == item["refresh_evidence_sha256"]
                    for ref in input_refs
                )
            ]
            if len(matches) != 1:
                raise ValueError("derivation B parent admission is ambiguous or missing")
            return matches[0]

        expected_ancestors = derivation_helper.validate_processor_parent_graph(
            list(parent_id_set),
            load_checkpoint=load_lineage_checkpoint,
            admission_for=admitted_observation_for,
            original_observation=original,
            expected_ancestor_generation_ids=envelope["ancestor_generation_ids"],
            forbidden_generation_id=checkpoint.get("generation_id"),
        )
        if selected_row.get("candidate", {}).get("generation_id") != envelope["canonical_parent_processor"]["generation_id"]:
            raise ValueError("canonical readback does not select its exact B producer")
        active_records = [
            row for row in journal.get("records", []) if isinstance(row, Mapping)
            and row.get("superseded_by") is None
            and row.get("status") in {"merged", "publication-pending", "published", "read-back-confirmed"}
            and isinstance(row.get("candidate"), Mapping)
            and row["candidate"].get("source_id") == original["source_id"]
            and row["candidate"].get("scope") == original["source_scope"]
            and row["candidate"].get("registry_sha256") == baseline["registry_sha256"]
        ]
        if len(active_records) != 1 or active_records[0] != selected_row:
            raise ValueError("canonical readback is ambiguous for this original observation")

        # The PR body/head/base/merge are independently read back once; the
        # frozen journal locator is not used as a substitute for GitHub state.
        readback = gh_pr_readback(root, envelope["canonical_parent_readback"]["repository"], int(envelope["canonical_parent_readback"]["pr_number"]))
        reference = envelope["canonical_parent_readback"]
        merge_commit = readback.get("mergeCommit")
        observed_merge_sha = merge_commit.get("oid") if isinstance(merge_commit, Mapping) else None
        body = readback.get("body")
        if (
            readback.get("number") != reference["pr_number"]
            or readback.get("state") != "MERGED"
            or readback.get("repository") != reference["repository"]
            or readback.get("headRepository") != reference["repository"]
            or readback.get("headRefName") != reference["pr_branch"]
            or readback.get("headRefOid") != reference["pr_head_sha"]
            or readback.get("baseRefName") != "main"
            or observed_merge_sha != reference["merge_sha"]
            or not isinstance(body, str)
            or hashlib.sha256(body.encode("utf-8")).hexdigest() != reference["pr_body_sha256"]
            or body != selected_row.get("ownership", {}).get("body")
            or readback.get("merged") is not True
        ):
            raise ValueError("canonical PR API readback differs from the exact merged journal ownership")
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError, PromotionError) as exc:
        raise PromotionError("processor same-observation lineage failed strict C validation") from exc


def bundle_matches_current_canonical(
    bundle: Mapping[str, Any],
    canonical_identity: Mapping[str, Any],
) -> bool:
    return (
        bundle.get("registry_path") == canonical_identity.get("registry_path")
        and type(bundle.get("registry_bytes")) is int
        and bundle.get("registry_bytes") == canonical_identity.get("registry_bytes")
        and bundle.get("registry_sha256") == canonical_identity.get("registry_sha256")
    )


def parse_git_lfs_pointer_identity(pointer: bytes) -> tuple[str, int]:
    try:
        lines = pointer.decode("ascii").splitlines()
    except UnicodeDecodeError as exc:
        raise PromotionError("pinned Git LFS registry pointer is not ASCII") from exc
    values: dict[str, str] = {}
    for line in lines:
        if " " not in line:
            continue
        key, value = line.split(" ", 1)
        if key in values:
            raise PromotionError("pinned Git LFS registry pointer contains duplicate fields")
        values[key] = value
    oid = values.get("oid", "")
    if values.get("version") not in {"https://git-lfs.github.com/spec/v1", "https://huggingface.co/datasets/StatPan/datapan-registry/spec/v1"} or not oid.startswith("sha256:"):
        raise PromotionError("pinned main registry blob is not a supported Git LFS pointer")
    digest = oid.removeprefix("sha256:")
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise PromotionError("pinned Git LFS registry pointer digest is invalid")
    try:
        size = int(values.get("size", ""))
    except ValueError as exc:
        raise PromotionError("pinned Git LFS registry pointer size is invalid") from exc
    if size < 1:
        raise PromotionError("pinned Git LFS registry pointer size is invalid")
    return digest, size


def candidate_generated_file_allowlist(root: pathlib.Path, generation_id: str) -> set[str]:
    allowed = set(GENERATED_FILE_ALLOWLIST)
    allowed.update(
        (REVIEW_DIR / generation_id / name).as_posix()
        for name in ("semantic-diff.json", "regeneration-queue.json", "quarantine.json", "composition-receipt.json")
    )
    allowed.update(
        (pathlib.Path("examples/diagnostic-envelope") / path.name).as_posix()
        for path in (root / "drafts/diagnostic-envelope/fixtures").glob("*.json")
    )
    return allowed


def changed_repository_paths(root: pathlib.Path) -> list[str]:
    tracked = command(("git", "diff", "--name-only", "-z", "HEAD"), root).stdout
    untracked = command(("git", "ls-files", "--others", "--exclude-standard", "-z"), root).stdout
    return sorted({path for path in (*tracked.split("\0"), *untracked.split("\0")) if path})


def stage_candidate_outputs(root: pathlib.Path, generation_id: str) -> list[str]:
    changed = changed_repository_paths(root)
    allowed = candidate_generated_file_allowlist(root, generation_id)
    unexpected = sorted(set(changed) - allowed)
    if unexpected:
        raise PromotionError("candidate generation modified files outside its explicit output allowlist: " + ", ".join(unexpected))
    if "data/data-go-kr.registry.json" not in changed or "manifest.json" not in changed:
        raise PromotionError("candidate generation did not update the canonical payload and release manifest")
    if not changed:
        raise PromotionError("candidate generation produced no source changes to stage")
    command(("git", "add", "--", *changed), root)
    staged_raw = command(("git", "diff", "--cached", "--name-only", "-z", "HEAD"), root).stdout
    unstaged_raw = command(("git", "diff", "--name-only", "-z"), root).stdout
    untracked_raw = command(("git", "ls-files", "--others", "--exclude-standard", "-z"), root).stdout
    staged = {path for path in staged_raw.split("\0") if path}
    if staged != set(changed) or unstaged_raw.strip("\0") or untracked_raw.strip("\0"):
        raise PromotionError("explicit candidate staging did not capture exactly the reviewed generated file set")
    return changed


def update_registry_review_artifacts(root: pathlib.Path, generation_id: str, bundle_dir: pathlib.Path) -> pathlib.Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", generation_id):
        raise PromotionError("unsafe generation identity")
    parent = root / REVIEW_DIR
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / generation_id
    stage = parent / f".{generation_id}.datapan-stage"
    names = ("semantic-diff.json", "regeneration-queue.json", "quarantine.json", "composition-receipt.json")

    def check(directory: pathlib.Path, allowed: set[str]) -> None:
        if directory.is_symlink() or not directory.is_dir():
            raise PromotionError("generation review artifact directory is not a regular owned directory")
        for child in directory.iterdir():
            if child.name not in allowed or child.is_symlink() or not child.is_file():
                raise PromotionError("generation review artifact directory contains an unexpected entry")

    def clean_stage() -> None:
        if stage.exists() or stage.is_symlink():
            check(stage, set(names) | {atomic_output.temporary_name(n) for n in names})
            for child in stage.iterdir():
                child.unlink()
            stage.rmdir()

    with atomic_output.locked_directory(parent) as directory:
        if target.exists() or target.is_symlink():
            check(target, set(names))
        clean_stage()
        stage.mkdir()
        try:
            for name in names:
                atomic_output.atomic_write(stage / name, (bundle_dir / name).read_bytes())
            atomic_output.activate_directory(stage, target)
            os.fsync(directory)
        finally:
            clean_stage()
    return target


def validate_generation_identity(checkpoint: Mapping[str, Any]) -> None:
    generation_id = checkpoint.get("generation_id")
    if not isinstance(generation_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", generation_id):
        raise PromotionError("processor generation id is not a safe bounded path/marker identity")


def validate_no_candidate_processor_result(
    bundle_dir: pathlib.Path,
    *,
    repository: str,
    workflow_run_id: str,
    workflow_run_attempt: str,
) -> dict[str, Any] | None:
    """Recognize only a current-run idle/replay result with no candidate bundle."""
    if repository.lower() != "statpan/datapan-registry":
        raise PromotionError("idle processor result repository is outside the admitted source")
    result_path = bundle_dir / "upstream-catalogue-processing-result.json"
    if not result_path.is_file() or result_path.is_symlink():
        return None
    result = load_object(result_path)
    if result.get("status") != "idle":
        return None
    children = list(bundle_dir.iterdir())
    if len(children) != 1 or children[0] != result_path:
        raise PromotionError("idle processor result must be the only file in its immutable run artifact")
    if "generation_id" in result:
        raise PromotionError("idle processor result unexpectedly identifies a candidate generation")
    processor_run_id = f"{workflow_run_id}-{workflow_run_attempt}"
    if result.get("reason") == "exact_producer_delivery_replay":
        expected_keys = {
            "status", "reason", "processing_replay", "candidate_available", "source_id",
            "producer_run_id", "processor_run_id", "processor_artifact_run_id",
        }
        if set(result) != expected_keys:
            raise PromotionError("producer replay result fields differ from the frozen #657 contract")
        if (
            result.get("processing_replay") is not True
            or result.get("candidate_available") is not False
            or result.get("source_id") != "data_go_kr"
            or result.get("processor_run_id") != processor_run_id
            or result.get("processor_artifact_run_id") != workflow_run_id
            or not re.fullmatch(r"[0-9]{6,20}", str(result.get("producer_run_id", "")))
        ):
            raise PromotionError("producer replay result does not bind the exact processor/source identity")
    elif result.get("reason") == "no_active_generation":
        if set(result) != {"status", "reason"}:
            raise PromotionError("empty-queue idle result contains unexpected candidate identity")
    else:
        raise PromotionError("idle processor result reason is not an admitted no-candidate state")
    return {
        "status": "no-candidate",
        "reason": result["reason"],
        "source_id": result.get("source_id", "data_go_kr"),
        "processor_run_id": processor_run_id,
        "candidate_available": False,
    }


def manual_review_status(root: pathlib.Path) -> str:
    report = load_object(root / "reports/credential-runtime-manual-review-acceptance.json")
    summary = report.get("summary")
    if not isinstance(summary, dict):
        raise PromotionError("manual-review acceptance report has no summary object")
    status = summary.get("acceptance_status")
    if status not in {"accepted", "revalidation_required", "unproven"}:
        raise PromotionError("manual-review acceptance report is malformed or has an unsupported status")
    if summary.get("accepted") is not (status == "accepted"):
        raise PromotionError("manual-review acceptance summary does not agree with its current effective status")
    return str(status)


def finish_review_policy_status(root: pathlib.Path) -> str:
    """Return whether this repository explicitly configures a supported Gira policy.

    Gira accepts only ``required`` and ``none``. ``none`` still means a policy
    was configured: it explicitly waives GitHub APPROVED evidence while leaving
    independent Astra review and CI requirements in force. Require one unique
    top-level key so nested ``profiles.*.review_policy`` metadata, duplicate
    YAML keys, malformed documents, and unsupported values fail closed.
    """
    try:
        text = (root / ".gira/config.yaml").read_text(encoding="utf-8")
        document = yaml.compose(text, Loader=yaml.SafeLoader)
        if not isinstance(document, yaml.MappingNode):
            return "unconfigured"
        keys: set[str] = set()
        for key_node, _value_node in document.value:
            if not isinstance(key_node, yaml.ScalarNode) or key_node.tag != "tag:yaml.org,2002:str":
                return "unconfigured"
            key = key_node.value
            if key in keys:
                return "unconfigured"
            keys.add(key)
        if "finish_review_policy" not in keys:
            return "unconfigured"
        config = yaml.safe_load(text)
    except (OSError, UnicodeError, yaml.YAMLError, TypeError, ValueError):
        return "unconfigured"
    if not isinstance(config, dict):
        return "unconfigured"
    policy = config.get("finish_review_policy")
    if not isinstance(policy, str) or policy.strip().casefold() not in {
        "none",
        "required",
        "required_or_recorded_independent",
    }:
        return "unconfigured"
    return "configured"


def gh_json(root: pathlib.Path, *arguments: str) -> Any:
    result = command(("gh", *arguments), root)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PromotionError("GitHub CLI returned invalid JSON") from exc


def repository_owner_id(helper: Any, repository: str, source_id: str, scope: str) -> str:
    return helper.owner_id(repository, source_id, scope)


def issue_marker(owner_id: str, generation_id: str) -> str:
    return f"<!-- {PROMOTION_ISSUE_MARKER}{owner_id.removeprefix('datapan-canonical-update:v1:')} generation={generation_id} -->"


def ensure_candidate_issue(
    root: pathlib.Path,
    repository: str,
    candidate: Mapping[str, Any],
    owner: str,
    existing_issue_number: int = 0,
) -> tuple[int, str]:
    """Reuse an issue only when its durable ownership marker matches exactly."""
    marker = issue_marker(owner, str(candidate["generation_id"]))
    issues = gh_json(root, "issue", "list", "--repo", repository, "--state", "all", "--limit", "1000", "--json", "number,title,body,url,state,labels")
    matches = [row for row in issues if isinstance(row.get("body"), str) and marker in row["body"]]
    open_matches = [row for row in matches if str(row.get("state", "")).upper() == "OPEN"]
    if len(open_matches) > 1:
        raise PromotionError("duplicate_candidate_issues: preserve all issues and resolve ownership before retry")
    if existing_issue_number:
        existing = gh_json(root, "issue", "view", str(existing_issue_number), "--repo", repository, "--json", "number,title,body,url,state")
        stable_prefix = f"<!-- {PROMOTION_ISSUE_MARKER}{owner.removeprefix('datapan-canonical-update:v1:')} "
        if existing.get("state") != "OPEN" or not isinstance(existing.get("body"), str) or not existing["body"].startswith(stable_prefix):
            raise PromotionError("durable candidate issue is closed or no longer owned; preserve its history")
        if open_matches and int(open_matches[0].get("number", 0)) != existing_issue_number:
            raise PromotionError("candidate issue differs from the durable open-PR ownership receipt")
        if marker not in existing["body"]:
            body_path = root / ".datapan/candidate-issue.md"
            body_path.parent.mkdir(parents=True, exist_ok=True)
            body_path.write_text("\n".join((
                marker, "", "Parent work: #655", "",
                "This bounded automation issue tracks one owned canonical registry update PR. Review the exact candidate source, scoped composition, generated release evidence, and repository validation before merge. This issue does not authorize merging or Hugging Face publication.", "",
                f"Source: `{candidate['source_id']}`", f"Scope: `{candidate['scope']}`", f"Generation: `{candidate['generation_id']}`", "",
            )), encoding="utf-8")
            command(("gh", "issue", "edit", str(existing_issue_number), "--repo", repository,
                     "--title", f"Review canonical registry update: {candidate['source_id']} ({candidate['generation_id']})",
                     "--body-file", str(body_path)), root)
        return existing_issue_number, str(existing.get("url", ""))
    if open_matches:
        issue = open_matches[0]
        return int(issue["number"]), str(issue.get("url", ""))

    body = "\n".join((
        marker,
        "",
        "Parent work: #655",
        "",
        "This bounded automation issue tracks one owned canonical registry update PR. Review the exact candidate source, scoped composition, generated release evidence, and repository validation before merge. This issue does not authorize merging or Hugging Face publication.",
        "",
        f"Source: `{candidate['source_id']}`",
        f"Scope: `{candidate['scope']}`",
        f"Generation: `{candidate['generation_id']}`",
    ))
    body_path = root / ".datapan/candidate-issue.md"
    body_path.parent.mkdir(parents=True, exist_ok=True)
    body_path.write_text(body + "\n", encoding="utf-8")
    title = f"Review canonical registry update: {candidate['source_id']} ({candidate['generation_id']})"
    output = command((
        "gh", "issue", "create", "--repo", repository, "--title", title,
        "--body-file", str(body_path), "--label", "type:task", "--label", "status:ready", "--label", "priority:p1",
    ), root)
    url = output.stdout.strip().splitlines()[-1] if output.stdout.strip() else ""
    match = re.search(r"/issues/(\d+)$", url)
    if not match:
        # A create response can be lost after the server committed. Resolve by
        # the stable marker before any retry can create another issue.
        reread = gh_json(root, "issue", "list", "--repo", repository, "--state", "all", "--limit", "1000", "--json", "number,title,body,url,state,labels")
        recovered = [
            row for row in reread
            if isinstance(row.get("body"), str)
            and marker in row["body"]
            and str(row.get("state", "")).upper() == "OPEN"
        ]
        if len(recovered) != 1 or recovered[0].get("state") != "OPEN":
            raise PromotionError("candidate issue creation lacks an authoritative marker read-back")
        return int(recovered[0]["number"]), str(recovered[0].get("url", ""))
    return int(match.group(1)), url


def gh_open_prs(root: pathlib.Path, repository: str) -> list[dict[str, Any]]:
    values = gh_json(root, "pr", "list", "--repo", repository, "--state", "all", "--limit", "1000", "--json", "number,url,state,body,headRefName,headRefOid,baseRefName,mergeCommit")
    rows: list[dict[str, Any]] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        body = value.get("body") if isinstance(value.get("body"), str) else ""
        owner_match = re.search(r"<!-- (datapan-canonical-update:v1:[a-f0-9]{64}) generation=([^ ]+) -->", body)
        rows.append({
            "number": int(value.get("number", 0)),
            "url": str(value.get("url", "")),
            "state": str(value.get("state", "")).lower(),
            "body": body,
            "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "head_sha": value.get("headRefOid"),
            "head_ref": value.get("headRefName"),
            "base_ref": value.get("baseRefName"),
            "merge_commit_sha": (value.get("mergeCommit") or {}).get("oid") if isinstance(value.get("mergeCommit"), dict) else None,
            "owner_id": owner_match.group(1) if owner_match else "",
            "generation_id": owner_match.group(2) if owner_match else "",
        })
    return rows


def gh_pr_readback(root: pathlib.Path, repository: str, number: int) -> dict[str, Any]:
    value = gh_json(root, "pr", "view", str(number), "--repo", repository, "--json", "number,url,state,body,headRefName,headRefOid,baseRefName,mergeCommit")
    pull = gh_rest_json(root, f"repos/{repository}/pulls/{number}", "--method", "GET")
    base = pull.get("base") if isinstance(pull, Mapping) else None
    head = pull.get("head") if isinstance(pull, Mapping) else None
    authoritative_base_sha = base.get("sha") if isinstance(base, Mapping) else None
    base_repository = base.get("repo") if isinstance(base, Mapping) else None
    head_repository = head.get("repo") if isinstance(head, Mapping) else None
    authoritative_base = base_repository.get("full_name") if isinstance(base_repository, Mapping) else None
    authoritative_head = head_repository.get("full_name") if isinstance(head_repository, Mapping) else None
    return {
        "number": value.get("number"), "url": value.get("url"), "state": value.get("state"),
        "body": value.get("body"), "headRefName": value.get("headRefName"),
        "headRefOid": value.get("headRefOid"), "baseRefName": value.get("baseRefName"),
        "baseRefOid": authoritative_base_sha,
        "mergeCommit": value.get("mergeCommit"),
        "repository": authoritative_base,
        "headRepository": authoritative_head,
        "merged": pull.get("merged") if isinstance(pull, Mapping) else None,
        "mergedAt": pull.get("merged_at") if isinstance(pull, Mapping) else None,
    }


def promotion_journal_worktree(root: pathlib.Path, path: pathlib.Path, source_base_sha: str) -> tuple[str | None, bool]:
    """Create an isolated worktree at the exact currently observed journal ref."""
    module = load_module(root / "scripts/materialize-canonical-registry.py", "journal_git_helper")
    ref = f"refs/heads/{STATE_BRANCH}"
    current = pr_helper_remote_sha(module, root, ref)
    if current:
        try:
            module.git_output(["fetch", "--no-tags", "origin", f"+{ref}:refs/remotes/origin/canonical-update-state"], root, availability=True)
        except module.AvailabilityError as exc:
            raise PromotionError("promotion state branch could not be fetched for compare-and-swap") from exc
        base = "refs/remotes/origin/canonical-update-state"
    else:
        base = source_base_sha
    result = subprocess.run(("git", "worktree", "add", "--detach", str(path), base), cwd=root, text=True, capture_output=True, check=False)
    if result.returncode != 0:
        raise PromotionError("promotion state worktree could not be created from the observed state branch")
    return current, current is not None


def pr_helper_remote_sha(module: Any, root: pathlib.Path, ref: str) -> str | None:
    try:
        result = module.git_output(["ls-remote", "--heads", "origin", ref], root, availability=True)
    except module.AvailabilityError as exc:
        raise PromotionError("promotion state branch read failed") from exc
    matches = [line.split("\t", 1)[0] for line in result.decode("ascii", errors="replace").splitlines() if line.endswith("\t" + ref)]
    if len(matches) > 1:
        raise PromotionError("promotion state branch returned duplicate refs")
    return matches[0] if matches else None


def assert_remote_main_sha(root: pathlib.Path, expected_sha: str) -> None:
    if not re.fullmatch(r"[a-f0-9]{40}", expected_sha):
        raise PromotionError("trusted source refresh target main is not a full immutable Git SHA")
    result = command(("git", "ls-remote", "--heads", "origin", "refs/heads/main"), root)
    rows = [line.split("\t", 1)[0] for line in result.stdout.splitlines() if line.endswith("\trefs/heads/main")]
    if rows != [expected_sha]:
        raise PromotionError("trusted source refresh target main moved; preserve the owned PR and re-read")


def assert_predecessor_base_is_ancestor(
    root: pathlib.Path, predecessor_base_sha: str, target_main_sha: str,
) -> None:
    if not re.fullmatch(r"[a-f0-9]{40}", predecessor_base_sha):
        raise PromotionError("source refresh predecessor base is not a full immutable Git SHA")
    if not re.fullmatch(r"[a-f0-9]{40}", target_main_sha):
        raise PromotionError("source refresh target main is not a full immutable Git SHA")
    result = command(
        ("git", "merge-base", "--is-ancestor", predecessor_base_sha, target_main_sha),
        root, allowed_returncodes=frozenset({0, 1}),
    )
    if result.returncode != 0:
        raise PromotionError("source refresh target main is not a descendant of the predecessor candidate base")


def persist_journal_record(
    root: pathlib.Path,
    source_base_sha: str,
    receipt: Mapping[str, Any],
    *,
    observed_at: str,
    expected_ci: Any = CI_EXPECTATION_UNSET,
    supersede_from: Mapping[str, Any] | None = None,
    expected_state_sha: Any = STATE_EXPECTATION_UNSET,
) -> str | None:
    helper = load_module(root / "scripts/canonical_update_pr.py", "canonical_update_journal_helper")
    schema = load_object(root / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json")
    path = root / ".datapan/promotion-state-worktree"
    if path.exists():
        subprocess.run(("git", "worktree", "remove", "--force", str(path)), cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        shutil.rmtree(path, ignore_errors=True)
    old_sha, _ = promotion_journal_worktree(root, path, source_base_sha)
    try:
        if expected_state_sha is not STATE_EXPECTATION_UNSET and old_sha != expected_state_sha:
            raise PromotionError("promotion state compare-and-swap conflict: durable journal changed during refresh")
        journal_path = path / JOURNAL_PATH
        journal = None
        if journal_path.is_file():
            journal = load_object(journal_path)
            helper.validate_journal(journal, schema)
        if expected_ci is not CI_EXPECTATION_UNSET:
            try:
                helper.assert_ci_compare_and_swap(journal, receipt, expected_ci)
            except helper.AdmissionError as exc:
                raise PromotionError(str(exc)) from exc
        updated = helper.append_journal_record(
            journal, receipt, repository=str(receipt["candidate"]["repository"]),
            observed_at=observed_at, supersede_from=supersede_from,
        )
        helper.validate_journal(updated, schema)
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_output.atomic_write(journal_path, json.dumps(updated, ensure_ascii=False, indent=2).encode("utf-8") + b"\n")
        command(("git", "-C", str(path), "add", "--", JOURNAL_PATH.as_posix()), root)
        staged = command(("git", "-C", str(path), "diff", "--cached", "--quiet"), root, allowed_returncodes=frozenset({0, 1}))
        if staged.returncode == 0:
            return old_sha
        command(("git", "-C", str(path), "-c", "user.name=datapan-canonical-update[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com", "commit", "-m", "Record canonical update promotion acknowledgement"), root)
        new_sha = command(("git", "-C", str(path), "rev-parse", "HEAD"), root).stdout.strip()
        ref = f"refs/heads/{STATE_BRANCH}"
        lease = f"--force-with-lease={ref}:{old_sha or ''}"
        command(("git", "-C", str(path), "push", "--no-verify", lease, "origin", f"{new_sha}:{ref}"), root)
        observed = pr_helper_remote_sha(helper.load_materializer(root), root, ref)
        if observed != new_sha:
            raise PromotionError("promotion state branch read-back differs from the exact journal commit")
        return new_sha
    finally:
        subprocess.run(("git", "worktree", "remove", "--force", str(path)), cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def load_promotion_journal_snapshot(root: pathlib.Path) -> tuple[dict[str, Any] | None, str | None]:
    helper = load_module(root / "scripts/canonical_update_pr.py", "canonical_update_journal_reader")
    module = helper.load_materializer(root)
    ref = f"refs/heads/{STATE_BRANCH}"
    sha = pr_helper_remote_sha(module, root, ref)
    if not sha:
        return None, None
    try:
        module.git_output(["fetch", "--no-tags", "origin", f"+{ref}:refs/remotes/origin/canonical-update-state"], root, availability=True)
    except module.AvailabilityError as exc:
        raise PromotionError("promotion state branch could not be fetched") from exc
    try:
        raw = module.git_output(["show", f"{sha}:{JOURNAL_PATH.as_posix()}"], root)
    except module.IntegrityError:
        return None, sha
    try:
        journal = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PromotionError("promotion state journal is malformed JSON") from exc
    helper.validate_journal(journal, load_object(root / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json"))
    return journal, sha


def load_promotion_journal(root: pathlib.Path) -> dict[str, Any] | None:
    return load_promotion_journal_snapshot(root)[0]


def ensure_verify_release_ci(root: pathlib.Path, receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Reconcile or dispatch the exact owned PR head and persist every CI step to its journal row."""
    module = load_module(root / "scripts/canonical_update_ci.py", "canonical_update_ci")
    ownership_helper = load_module(root / "scripts/canonical_update_pr.py", "canonical_update_pr_ci_ownership")
    repository = str(receipt.get("candidate", {}).get("repository", ""))
    candidate = receipt.get("candidate", {})
    source_id = str(candidate.get("source_id", ""))
    scope = str(candidate.get("scope", ""))
    generation_id = str(candidate.get("generation_id", ""))
    registry_sha256 = str(candidate.get("registry_sha256", ""))
    candidate_head_sha = str(candidate.get("head_sha", ""))
    current_journal = load_promotion_journal(root)
    current = journal_record_for(
        current_journal, source_id, scope, generation_id, registry_sha256,
        candidate_head_sha=candidate_head_sha,
    )
    if current is None:
        raise PromotionError("owned PR has no durable promotion receipt before verify-release CI")
    if current.get("superseded_by") is not None:
        raise PromotionError("verify-release CI cannot gate a superseded candidate revision")
    if current.get("status") not in {"prepared", "pending-review"} or current.get("pr", {}).get("number", 0) < 1:
        raise PromotionError("verify-release CI is limited to a durably owned active candidate PR")
    expected_ci = json.loads(json.dumps(current.get("ci"))) if current.get("ci") is not None else None
    source_base_sha = command(("git", "rev-parse", "HEAD"), root).stdout.strip()

    def persist_ci(entry: dict[str, Any]) -> None:
        nonlocal expected_ci
        latest_journal = load_promotion_journal(root)
        latest = journal_record_for(
            latest_journal, source_id, scope, generation_id, registry_sha256,
            candidate_head_sha=candidate_head_sha,
        )
        if latest is None:
            raise PromotionError("verify-release CI candidate disappeared from the durable state branch")
        updated = json.loads(json.dumps(latest))
        updated["ci"] = json.loads(json.dumps(entry))
        persist_journal_record(
            root, source_base_sha, updated,
            observed_at=dt.datetime.now(dt.timezone.utc).isoformat(),
            expected_ci=expected_ci,
        )
        expected_ci = json.loads(json.dumps(entry))

    def dispatch(branch: str, inputs: Mapping[str, str]) -> tuple[int | None, Mapping[str, Any] | None]:
        workflow = urllib.parse.quote(VERIFY_WORKFLOW_PATH, safe="")
        status, body = github_api_request("POST", f"repos/{repository}/actions/workflows/{workflow}/dispatches", {
            "ref": branch,
            "inputs": dict(inputs),
        })
        return status, body if isinstance(body, Mapping) else None

    result = module.ensure_verify_release_run(
        repository,
        current,
        lambda: gh_pr_readback(root, repository, int(current["pr"]["number"])),
        expected_ci,
        read_branch_sha=lambda branch: verify_release_branch_sha(repository, branch),
        list_matching_runs=list_verify_release_runs,
        dispatch=dispatch,
        read_run=lambda run_id: read_verify_release_run(repository, run_id),
        persist=persist_ci,
        branch_matches=ownership_helper.automation_branch_matches,
    )
    return result


def active_owned_pr(journal: Mapping[str, Any] | None, github_prs: Sequence[Mapping[str, Any]], helper: Any, candidate: Mapping[str, Any]) -> tuple[list[dict[str, Any]], int]:
    if not isinstance(journal, Mapping):
        related_github = [row for row in github_prs if row.get("owner_id") == helper.owner_id(candidate["repository"], candidate["source_id"], candidate["scope"]) and row.get("state") == "open"]
        if related_github:
            raise PromotionError("open_candidate_pr_without_durable_owner_receipt: preserve it and investigate state branch")
        return [], 0
    owner = helper.owner_id(candidate["repository"], candidate["source_id"], candidate["scope"])
    records = [
        row for row in journal.get("records", [])
        if row.get("ownership", {}).get("owner_id") == owner
        and row.get("superseded_by") is None
        and row.get("status") in {"prepared", "pending-review"}
        and row.get("pr", {}).get("number", 0) > 0
    ]
    active = []
    for record in records:
        number = int(record["pr"]["number"])
        matches = [row for row in github_prs if int(row.get("number", 0)) == number]
        if len(matches) != 1:
            raise PromotionError("durable candidate PR is not present in authoritative GitHub read-back")
        observed = matches[0]
        if observed.get("state") != "open":
            continue
        expected_head = record["candidate"]["head_sha"]
        expected_body = record["ownership"]["body_sha256"]
        if observed.get("head_sha") != expected_head:
            raise PromotionError("human_head_change: preserve the owned PR branch and stop")
        if observed.get("body_sha256") != expected_body:
            raise PromotionError("human_body_change: preserve the owned PR body and stop")
        if observed.get("owner_id") != owner:
            raise PromotionError("PR owner marker differs from durable promotion journal")
        active.append({
            "repository": candidate["repository"], "source_id": candidate["source_id"], "scope": candidate["scope"],
            "state": "open", "owner_id": owner, "number": number,
            "head_sha": observed["head_sha"], "automation_head_sha": expected_head,
            "body_sha256": observed["body_sha256"], "automation_body_sha256": expected_body,
            "candidate_head_sha": record["candidate"]["head_sha"],
            "manifest_sha256": record["candidate"]["manifest_sha256"],
            "registry_sha256": record["candidate"]["registry_sha256"],
        })
    if len(active) > 1:
        raise PromotionError("duplicate_open_prs: preserve all candidate branches and resolve ownership")
    issue = int(active[0].get("issue_number", 0)) if active else 0
    if active:
        source_record = next(row for row in records if int(row["pr"]["number"]) == active[0]["number"])
        issue = int(source_record.get("ownership", {}).get("issue_number", 0))
    return active, issue


def run_bound_validation(root: pathlib.Path, datapan_cli: pathlib.Path, candidate: Mapping[str, Any]) -> list[dict[str, Any]]:
    commands_by_check = {
        "registry_manifest": [
            ("python3", "scripts/sync-release-schema-artifacts.py", "--check"),
            ("python3", "scripts/sync-release-manifest-artifacts.py", "--check"),
        ],
        "denominator": [
            ("python3", "scripts/validate-data-go-kr-operation-manifest.py"),
            ("python3", "scripts/generate-operation-denominator-rollup.py", "--check"),
        ],
        "adapter": [
            ("python3", "scripts/validate-source-profiles.py"),
        ],
        "ledger": [("python3", "scripts/refresh-release-ledger-evidence.py", "--check")],
        "diagnostic_current_source_applicability": [
            ("python3", "scripts/generate-diagnostic-current-source-applicability.py", "--check"),
            ("python3", "scripts/validate-diagnostic-current-source-applicability.py"),
        ],
        "release": [
            ("python3", "scripts/validate-release-report-artifacts.py"),
            ("python3", "scripts/validate-release-receipt-boundary.py"),
            ("python3", "scripts/generate-diagnostic-publication.py", "--check"),
        ],
        "consumer": [("python3", "scripts/validate-release-consumer-compatibility.py")],
    }
    evidence: list[dict[str, Any]] = [{
        "name": "composition", "source_sha": candidate["head_sha"], "manifest_sha256": candidate["manifest_sha256"],
        "command": "#656 receipt schema + exact bundle digest/arithmetic validation", "exit_code": 0,
    }]
    for name, commands in commands_by_check.items():
        for argv in commands:
            completed = command(argv, root)
            evidence.append({
                "name": name, "source_sha": candidate["head_sha"], "manifest_sha256": candidate["manifest_sha256"],
                "command": shlex.join(argv), "exit_code": completed.returncode,
            })
    for argv in (
        ("python3", "scripts/validate-credential-runtime-manual-review-decision.py"),
        ("python3", "scripts/generate-credential-runtime-manual-review-acceptance.py", "--check"),
    ):
        completed = command(argv, root)
        evidence.append({
            "name": "manual_review_acceptance", "source_sha": candidate["head_sha"],
            "manifest_sha256": candidate["manifest_sha256"], "command": shlex.join(argv),
            "exit_code": completed.returncode,
        })
    return evidence


def refresh_pr_phase(
    target: Mapping[str, Any],
    predecessor: Mapping[str, Any],
    observed: Mapping[str, Any],
    helper: Any,
    *,
    require_repository: bool = True,
) -> str:
    """Classify only the three durable states of an owned PR refresh."""
    target_candidate = target.get("candidate", {})
    target_owner = target.get("ownership", {})
    target_pr = target.get("pr", {})
    old_candidate = predecessor.get("candidate", {})
    old_owner = predecessor.get("ownership", {})
    old_pr = predecessor.get("pr", {})
    if not helper._reference_matches_receipt(target.get("refresh_from", {}), predecessor):
        raise PromotionError("prepared refresh intent does not bind its exact predecessor head/body")
    target_main = target.get("refresh_target_main_sha")
    if target_main is not None and (
        not isinstance(target_main, str)
        or not re.fullmatch(r"[a-f0-9]{40}", target_main)
        or target_candidate.get("base_sha") != target_main
    ):
        raise PromotionError("prepared source refresh intent does not bind the exact trusted target main")
    if (
        target_owner.get("owner_id") != old_owner.get("owner_id")
        or target_owner.get("branch") != old_owner.get("branch")
        or target_owner.get("issue_number") != old_owner.get("issue_number")
        or target_pr.get("number") != old_pr.get("number")
        or target_pr.get("number", 0) < 1
    ):
        raise PromotionError("prepared refresh intent changed the owned issue, branch, or PR")
    if require_repository and (
        str(observed.get("repository", "")).casefold() != str(target_candidate.get("repository", "")).casefold()
        or str(observed.get("headRepository", "")).casefold() != str(target_candidate.get("repository", "")).casefold()
    ):
        raise PromotionError("owned PR base/head repository read-back differs from the candidate repository")
    if (
        str(observed.get("state", "")).upper() != "OPEN"
        or int(observed.get("number", 0)) != int(target_pr.get("number", 0))
        or observed.get("headRefName") != target_owner.get("branch")
        or observed.get("baseRefName") != "main"
    ):
        raise PromotionError("owned PR branch/base/number changed during candidate refresh")
    body = observed.get("body")
    if not isinstance(body, str):
        raise PromotionError("owned PR refresh read-back has no body")
    body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    claimed_body_sha = observed.get("body_sha256")
    if claimed_body_sha is not None and claimed_body_sha != body_sha:
        raise PromotionError("owned PR body digest differs from its API read-back")
    target_body = target_owner.get("body")
    if not isinstance(target_body, str) or hashlib.sha256(target_body.encode("utf-8")).hexdigest() != target_owner.get("body_sha256"):
        raise PromotionError("prepared refresh intent lacks its exact durable target body")
    owner = str(target_owner.get("owner_id", ""))
    old_marker = helper.body_marker(owner, str(old_candidate.get("generation_id", "")))
    new_marker = helper.body_marker(owner, str(target_candidate.get("generation_id", "")))
    if old_marker not in body and new_marker not in body:
        raise PromotionError("owned PR body no longer has either exact refresh owner marker")
    observed_head = str(observed.get("headRefOid", ""))
    old_head = str(old_candidate.get("head_sha", ""))
    target_head = str(target_candidate.get("head_sha", ""))
    old_body_sha = str(old_owner.get("body_sha256", ""))
    new_body_sha = str(target_owner.get("body_sha256", ""))
    if observed_head == old_head and body_sha == old_body_sha and old_marker in body:
        return "before-push"
    if observed_head == target_head and body_sha == old_body_sha and old_marker in body:
        return "after-push-before-body"
    if observed_head == target_head and body_sha == new_body_sha and new_marker in body:
        return "after-body-edit"
    raise PromotionError("human_head_change_or_body_change: preserve the owned PR and stop refresh recovery")


def complete_prepared_refresh(
    root: pathlib.Path,
    repository: str,
    intent: Mapping[str, Any],
    predecessor: Mapping[str, Any],
    helper: Any,
    observed: Mapping[str, Any],
    *,
    controller_head_sha: str,
    journal_source_base_sha: str,
    expected_state_sha: Any,
    observed_at: str,
    run_url: str,
) -> dict[str, Any]:
    """Finish only an already-pushed exact refresh under the current trusted controller head."""
    candidate = intent.get("candidate", {})
    old_candidate = predecessor.get("candidate", {})
    owner = intent.get("ownership", {})
    old_owner = predecessor.get("ownership", {})
    explicit_source_refresh = isinstance(intent.get("refresh_target_main_sha"), str)
    predecessor_statuses = {"pending-review"} if explicit_source_refresh else {"pending-review", "prepared"}
    if (
        intent.get("status") != "prepared"
        or intent.get("superseded_by") is not None
        or predecessor.get("status") not in predecessor_statuses
        or predecessor.get("superseded_by") is not None
        or not helper._reference_matches_receipt(intent.get("refresh_from", {}), predecessor)
        or candidate.get("repository") != old_candidate.get("repository")
        or candidate.get("source_id") != old_candidate.get("source_id")
        or candidate.get("scope") != old_candidate.get("scope")
        or (
            explicit_source_refresh
            and (
                candidate.get("generation_id") != old_candidate.get("generation_id")
                or candidate.get("registry_sha256") != old_candidate.get("registry_sha256")
                or candidate.get("composition_receipt_sha256") != old_candidate.get("composition_receipt_sha256")
            )
        )
        or owner.get("owner_id") != old_owner.get("owner_id")
        or owner.get("branch") != old_owner.get("branch")
        or owner.get("issue_number") != old_owner.get("issue_number")
        or intent.get("pr", {}).get("number") != predecessor.get("pr", {}).get("number")
    ):
        raise PromotionError("prepared refresh transaction changed its exact predecessor, B payload, issue, branch, or PR")
    phase = refresh_pr_phase(intent, predecessor, observed, helper)
    if phase == "before-push":
        raise PromotionError("prepared refresh has not pushed its exact successor head")
    number = int(intent.get("pr", {}).get("number", 0))
    body = owner.get("body")
    if not isinstance(body, str) or not body:
        raise PromotionError("prepared refresh intent has no exact target body")
    if phase == "after-push-before-body":
        # The persisted exact head is already on the owned PR. Finish only its
        # matching body under the currently checked-out trusted controller.
        assert_remote_main_sha(root, controller_head_sha)
        body_path = root / ".datapan/candidate-pr.md"
        body_path.parent.mkdir(parents=True, exist_ok=True)
        body_path.write_text(body, encoding="utf-8")
        try:
            command((
                "gh", "pr", "edit", str(number), "--repo", repository,
                "--title", pr_title(candidate), "--body-file", str(body_path),
            ), root)
        except (OSError, subprocess.SubprocessError, PromotionError):
            # GitHub may have accepted the body edit before the local command
            # reported failure. Only a fresh exact API read-back can decide.
            pass
        observed = gh_pr_readback(root, repository, number)
        phase = refresh_pr_phase(intent, predecessor, observed, helper)
        if phase != "after-body-edit":
            raise PromotionError("refresh body edit did not read back the exact target head and body")
    elif phase != "after-body-edit":
        raise PromotionError("prepared refresh is not at an exact recoverable PR phase")

    # Main may have advanced beyond the immutable target after the candidate
    # branch was pushed. The current workflow must still be executing from the
    # latest trusted main, while the durable intent authorizes only this exact
    # already-applied head/body transaction.
    assert_remote_main_sha(root, controller_head_sha)
    acknowledged = json.loads(json.dumps(intent))
    acknowledged["ownership"]["expected_head_sha"] = candidate["head_sha"]
    try:
        refreshed = helper.record_pr_readback(
            acknowledged, observed, observed_at=observed_at, run_url=run_url,
        )
    except helper.AdmissionError as exc:
        raise PromotionError("prepared refresh read-back could not bind its exact pending-review acknowledgement") from exc
    if (
        refreshed.get("candidate") != intent.get("candidate")
        or refreshed.get("ownership", {}).get("body_sha256") != owner.get("body_sha256")
        or refreshed.get("status") != "pending-review"
        or refreshed.get("pr", {}).get("number") != number
    ):
        raise PromotionError("prepared refresh acknowledgement changed immutable candidate identity or ownership")
    persist_journal_record(
        root, journal_source_base_sha, refreshed, observed_at=observed_at,
        # Keep the immutable reference bytes that were recorded in the intent.
        # Older references may omit the optional manifest digest while still
        # resolving unambiguously to this exact predecessor revision.
        supersede_from=intent["refresh_from"],
        expected_state_sha=expected_state_sha,
    )
    return refreshed


def validate_exact_open_pr(receipt: Mapping[str, Any], observed: Mapping[str, Any], helper: Any) -> None:
    candidate = receipt.get("candidate", {})
    ownership = receipt.get("ownership", {})
    pr = receipt.get("pr", {})
    body = observed.get("body")
    if (
        str(observed.get("repository", "")).casefold() != str(candidate.get("repository", "")).casefold()
        or str(observed.get("headRepository", "")).casefold() != str(candidate.get("repository", "")).casefold()
        or str(observed.get("state", "")).upper() != "OPEN"
        or int(observed.get("number", 0)) != int(pr.get("number", 0))
        or observed.get("headRefName") != ownership.get("branch")
        or observed.get("baseRefName") != "main"
        or observed.get("headRefOid") != candidate.get("head_sha")
        or not isinstance(body, str)
        or hashlib.sha256(body.encode("utf-8")).hexdigest() != ownership.get("body_sha256")
        or (isinstance(ownership.get("body"), str) and body != ownership.get("body"))
        or helper.body_marker(str(ownership.get("owner_id", "")), str(candidate.get("generation_id", ""))) not in body
    ):
        raise PromotionError("human_head_change_or_body_change: preserve the owned PR and stop")


def validate_existing_pr_api_readback(
    observed: Mapping[str, Any],
    journal: Mapping[str, Any] | None,
    existing: Sequence[Mapping[str, Any]],
    helper: Any,
) -> None:
    """Bind an existing PR to its exact durable revision before any candidate upload."""
    if len(existing) != 1 or not isinstance(journal, Mapping):
        raise PromotionError("owned PR read-back has no unique durable revision receipt")
    reference = existing[0].get("revision_ref")
    if not isinstance(reference, Mapping):
        raise PromotionError("owned PR list result has no exact durable revision identity")
    receipt = journal_record_for(
        journal,
        str(reference.get("source_id", "")),
        str(reference.get("scope", "")),
        str(reference.get("generation_id", "")),
        str(reference.get("registry_sha256", "")),
        candidate_head_sha=str(reference.get("head_sha", "")),
    )
    if receipt is None or not helper._reference_matches_receipt(reference, receipt):
        raise PromotionError("owned PR read-back revision differs from its durable journal identity")
    if int(receipt.get("pr", {}).get("number", 0)) == 0:
        candidate = receipt.get("candidate", {})
        ownership = receipt.get("ownership", {})
        body = observed.get("body")
        if (
            str(observed.get("repository", "")).casefold() != str(candidate.get("repository", "")).casefold()
            or str(observed.get("headRepository", "")).casefold() != str(candidate.get("repository", "")).casefold()
            or str(observed.get("state", "")).upper() != "OPEN"
            or int(observed.get("number", 0)) < 1
            or observed.get("headRefName") != ownership.get("branch")
            or observed.get("baseRefName") != "main"
            or observed.get("headRefOid") != candidate.get("head_sha")
            or not isinstance(body, str)
            or hashlib.sha256(body.encode("utf-8")).hexdigest() != ownership.get("body_sha256")
            or (isinstance(ownership.get("body"), str) and body != ownership.get("body"))
            or helper.body_marker(str(ownership.get("owner_id", "")), str(candidate.get("generation_id", ""))) not in body
        ):
            raise PromotionError("interrupted PR creation read-back differs from its exact prepared owner/head/body")
        return
    if isinstance(receipt.get("refresh_from"), Mapping):
        validate_exact_open_pr(receipt, observed, helper)
        return
    intents = [
        row for row in journal.get("records", [])
        if isinstance(row, Mapping)
        and row.get("status") == "prepared"
        and row.get("superseded_by") is None
        and row.get("refresh_from") == dict(reference)
        and int(row.get("pr", {}).get("number", 0)) == int(receipt.get("pr", {}).get("number", 0))
    ]
    if len(intents) > 1:
        raise PromotionError("multiple prepared refresh intents claim one owned PR head")
    if not intents:
        validate_exact_open_pr(receipt, observed, helper)
        return
    refresh_pr_phase(intents[0], receipt, observed, helper)


def validate_payload_readback_proof(
    payload: Any,
    *,
    repository: str,
    head_sha: str,
    manifest_sha256: str,
    registry_path: str,
    registry_bytes: int,
    registry_sha256: str,
) -> None:
    if not isinstance(payload, Mapping) or any(payload.get(key) != value for key, value in {
        "status": "verified",
        "repository": repository,
        "source_sha": head_sha,
        "manifest_sha256": manifest_sha256,
        "path": registry_path,
        "bytes": registry_bytes,
        "sha256": registry_sha256,
        "policy_path": "policy/registry-distribution.json",
    }.items()):
        raise PromotionError("prepared PR recovery lost the exact verified payload proof")
    provider = payload.get("provider")
    readback = payload.get("readback")
    if provider == "github-git-lfs":
        if payload.get("remote") != "origin" or payload.get("lfs_oid") != registry_sha256 or readback != "isolated_lfs_storage_verified":
            raise PromotionError("prepared PR recovery lost the exact verified Git LFS payload proof")
    elif provider == "huggingface-dataset":
        revision = payload.get("revision")
        if (
            readback != "anonymous_hf_resolve_sha256_verified"
            or not isinstance(revision, str)
            or re.fullmatch(r"[a-f0-9]{40}", revision) is None
            or revision == "0" * 40
        ):
            raise PromotionError("prepared PR recovery lost the exact verified Hugging Face payload proof")
    else:
        raise PromotionError("prepared PR recovery has an unsupported payload readback backend")


def validate_prepared_create_pr_readback(
    receipt: Mapping[str, Any],
    pull_requests: Sequence[Mapping[str, Any]],
    observed: Mapping[str, Any],
    remote_branch_sha: str | None,
    helper: Any,
    *,
    repository: str,
    source_id: str,
    scope: str,
    generation_id: str,
    registry_path: str,
    registry_bytes: int,
    registry_sha256: str,
    composition_receipt_sha256: str,
) -> int:
    """Require exact evidence for an unbound create or pending-review create receipt."""
    candidate = receipt.get("candidate")
    ownership = receipt.get("ownership")
    pr_record = receipt.get("pr")
    pr_number = pr_record.get("number") if isinstance(pr_record, Mapping) else None
    prepared_pr_zero = (
        receipt.get("status") == "prepared"
        and isinstance(pr_record, Mapping)
        and not isinstance(pr_number, bool)
        and pr_number == 0
        and pr_record.get("url") == ""
        and pr_record.get("state") == "missing"
        and pr_record.get("merge_commit_sha") is None
    )
    pending_pr_positive = (
        receipt.get("status") == "pending-review"
        and isinstance(pr_record, Mapping)
        and not isinstance(pr_number, bool)
        and isinstance(pr_number, int)
        and pr_number > 0
        and pr_record.get("url") == f"https://github.com/{repository}/pull/{pr_number}"
        and pr_record.get("state") == "open"
        and (
            pr_record.get("merge_commit_sha") is None
            or (
                isinstance(pr_record.get("merge_commit_sha"), str)
                and re.fullmatch(r"[a-f0-9]{40}", pr_record["merge_commit_sha"]) is not None
            )
        )
    )
    if (
        not (prepared_pr_zero or pending_pr_positive)
        or receipt.get("action") not in {"create", "create_replacement"}
        or receipt.get("refresh_from") is not None
        or receipt.get("superseded_by") is not None
        or not isinstance(candidate, Mapping)
        or not isinstance(ownership, Mapping)
        or not isinstance(pr_record, Mapping)
    ):
        raise PromotionError("owned create recovery requires an unsuperseded standalone create in prepared/pr-zero or pending-review/pr-positive state")

    if pending_pr_positive:
        acknowledgements = receipt.get("acknowledgements")
        pending_acknowledgements = [
            item for item in acknowledgements
            if isinstance(item, Mapping) and item.get("status") == "pending-review"
        ] if isinstance(acknowledgements, list) else []
        if len(pending_acknowledgements) != 1 or not helper.exact_pending_review_witness(receipt):
            raise PromotionError("pending-review PR recovery requires one exact immutable head/manifest/artifact/run-attempt acknowledgement")

    expected_candidate = {
        "repository": repository,
        "source_id": source_id,
        "scope": scope,
        "generation_id": generation_id,
        "registry_path": registry_path,
        "registry_bytes": registry_bytes,
        "registry_sha256": registry_sha256,
        "composition_receipt_sha256": composition_receipt_sha256,
    }
    if any(candidate.get(key) != value for key, value in expected_candidate.items()):
        raise PromotionError("prepared PR recovery candidate differs from the trusted processor bundle")
    for name in ("base_sha", "head_sha"):
        if (
            not isinstance(candidate.get(name), str)
            or not re.fullmatch(r"[a-f0-9]{40}", str(candidate.get(name)))
            or candidate.get(name) == "0" * 40
        ):
            raise PromotionError(f"prepared PR recovery candidate has an invalid {name}")
    for name in ("manifest_sha256", "registry_sha256", "composition_receipt_sha256"):
        if not isinstance(candidate.get(name), str) or not re.fullmatch(r"[a-f0-9]{64}", str(candidate.get(name))):
            raise PromotionError(f"prepared PR recovery candidate has an invalid {name}")
    if isinstance(candidate.get("registry_bytes"), bool) or not isinstance(candidate.get("registry_bytes"), int) or candidate["registry_bytes"] < 1:
        raise PromotionError("prepared PR recovery candidate has an invalid registry byte count")

    try:
        expected_owner = helper.owner_id(repository, source_id, scope)
    except Exception as exc:  # noqa: BLE001 - malformed durable ownership must fail closed
        raise PromotionError("prepared PR recovery ownership identity is invalid") from exc
    owner = ownership.get("owner_id")
    branch = ownership.get("branch")
    if not helper.automation_branch_matches(candidate, str(receipt["action"]), branch):
        raise PromotionError("prepared PR recovery branch is not an exact canonical or inherited owned branch")
    expected_branch = branch
    issue_number = ownership.get("issue_number")
    expected_head = ownership.get("expected_head_sha")
    if (
        owner != expected_owner
        or branch != expected_branch
        or expected_head not in {"0" * 40, candidate.get("head_sha")}
        or isinstance(issue_number, bool)
        or not isinstance(issue_number, int)
        or issue_number < 1
        or ownership.get("issue_url") != f"https://github.com/{repository}/issues/{issue_number}"
    ):
        raise PromotionError("prepared PR recovery owner, branch, expected head, or issue identity differs")

    body = ownership.get("body")
    body_sha = ownership.get("body_sha256")
    if (
        not isinstance(body, str)
        or not isinstance(body_sha, str)
        or not re.fullmatch(r"[a-f0-9]{64}", body_sha)
        or hashlib.sha256(body.encode("utf-8")).hexdigest() != body_sha
    ):
        raise PromotionError("prepared PR recovery body bytes or digest are invalid")
    required_body_lines = (
        helper.body_marker(expected_owner, generation_id),
        f"- Source: `{source_id}`; scope: `{scope}`",
        f"- Candidate base commit: `{candidate['base_sha']}`",
        f"- Registry artifact: `{registry_path}` ({registry_bytes} bytes, sha256 `{registry_sha256}`)",
        f"- Manifest sha256: `{candidate['manifest_sha256']}`",
        f"- Composition receipt sha256: `{composition_receipt_sha256}`",
        "- Full-scope freshness: `false`; publication allowed: `false`",
        f"Closes #{issue_number}",
    )
    body_lines = set(body.splitlines())
    close_refs = re.findall(r"(?im)^[ \t]*(?:Closes|Fixes|Resolves)[ \t]+#([1-9][0-9]*)[ \t]*$", body)
    if any(line not in body_lines for line in required_body_lines) or close_refs != [str(issue_number)]:
        raise PromotionError("prepared PR recovery body does not bind the exact candidate and issue")
    if helper.body_marker(expected_owner, generation_id) not in body:
        raise PromotionError("prepared PR recovery body is missing the exact owner and generation marker")

    payload = candidate.get("payload_readback")
    validate_payload_readback_proof(
        payload, repository=repository, head_sha=candidate["head_sha"],
        manifest_sha256=candidate["manifest_sha256"], registry_path=registry_path,
        registry_bytes=registry_bytes, registry_sha256=registry_sha256,
    )
    if (
        isinstance(payload.get("policy_bytes"), bool)
        or not isinstance(payload.get("policy_bytes"), int)
        or payload["policy_bytes"] < 1
        or not isinstance(payload.get("policy_sha256"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", payload["policy_sha256"])
        or not isinstance(payload.get("observed_at"), str)
        or not payload["observed_at"]
    ):
        raise PromotionError("prepared PR recovery has an invalid payload policy proof")

    checks = receipt.get("checks")
    if not isinstance(checks, Mapping) or any(checks.get(name) != "passed" for name in helper.REQUIRED_CHECKS):
        raise PromotionError("prepared PR recovery has incomplete source validation checks")
    manual_review = candidate.get("manual_review_acceptance_status")
    if manual_review not in helper.MANUAL_REVIEW_STATES or checks.get("manual_review_acceptance") != manual_review:
        raise PromotionError("prepared PR recovery changed the preserved manual-review status")
    applicability = checks.get("diagnostic_current_source_applicability")
    if applicability not in {"historical_scope_unchanged", "revalidation_required"}:
        raise PromotionError("prepared PR recovery has an invalid current-source applicability status")
    source_refresh = receipt.get("source_refresh_evidence")
    if not isinstance(source_refresh, Mapping) or any(source_refresh.get(key) != value for key, value in {
        "schema_version": "datapan.canonical-source-refresh-evidence.v1",
        "registry_path": registry_path,
        "registry_bytes": registry_bytes,
        "registry_sha256": registry_sha256,
        "manifest_sha256": candidate["manifest_sha256"],
    }.items()):
        raise PromotionError("prepared PR recovery lost the exact source-refresh validation receipt")
    source_applicability = source_refresh.get("diagnostic_current_source_applicability")
    if not isinstance(source_applicability, Mapping) or source_applicability.get("status") != applicability:
        raise PromotionError("prepared PR recovery changed source-applicability evidence")
    source_commands = source_refresh.get("commands")
    if not isinstance(source_commands, list) or len(source_commands) != 9 or any(
        not isinstance(item, Mapping)
        or item.get("exit_code") != 0
        or item.get("input_registry_sha256") != registry_sha256
        for item in source_commands
    ):
        raise PromotionError("prepared PR recovery has incomplete source-refresh command evidence")
    evidence = receipt.get("validation_evidence")
    required_evidence = set((*helper.REQUIRED_CHECKS, "manual_review_acceptance", "diagnostic_current_source_applicability"))
    if not isinstance(evidence, list) or any(
        not isinstance(item, Mapping)
        or item.get("exit_code") != 0
        or item.get("source_sha") != candidate["head_sha"]
        or item.get("manifest_sha256") != candidate["manifest_sha256"]
        for item in evidence
    ) or not required_evidence.issubset({
        item.get("name") for item in evidence
        if isinstance(item, Mapping) and isinstance(item.get("name"), str)
    }):
        raise PromotionError("prepared PR recovery lost the exact-head source-validation command evidence")

    related_open = [
        row for row in pull_requests
        if str(row.get("state", "")).upper() == "OPEN"
        and (
            row.get("owner_id") == expected_owner
            or row.get("generation_id") == generation_id
            or row.get("head_ref") == expected_branch
        )
    ]
    if len(related_open) != 1:
        raise PromotionError("prepared PR recovery requires exactly one open PR read-back for this owner and generation")
    row = related_open[0]
    number = row.get("number")
    if (
        isinstance(number, bool)
        or not isinstance(number, int)
        or number < 1
        or row.get("owner_id") != expected_owner
        or row.get("generation_id") != generation_id
        or row.get("head_ref") != expected_branch
        or row.get("base_ref") != "main"
        or row.get("head_sha") != candidate["head_sha"]
        or row.get("body") != body
        or row.get("body_sha256") != body_sha
        or (pending_pr_positive and number != pr_number)
        or (pending_pr_positive and row.get("url") != pr_record.get("url"))
    ):
        raise PromotionError("prepared PR recovery list read-back differs from the exact owned candidate")

    observed_body = observed.get("body")
    observed_number = observed.get("number")
    observed_merge = observed.get("mergeCommit")
    if observed_merge is None:
        observed_merge_sha = None
    elif (
        isinstance(observed_merge, Mapping)
        and isinstance(observed_merge.get("oid"), str)
        and re.fullmatch(r"[a-f0-9]{40}", observed_merge["oid"]) is not None
    ):
        observed_merge_sha = observed_merge["oid"]
    else:
        raise PromotionError("prepared PR recovery API returned a malformed merge commit identity")
    if (
        isinstance(observed_number, bool)
        or observed_number != number
        or observed.get("repository") != repository
        or observed.get("headRepository") != repository
        or str(observed.get("state", "")).upper() != "OPEN"
        or observed.get("headRefName") != expected_branch
        or observed.get("baseRefName") != "main"
        or observed.get("headRefOid") != candidate["head_sha"]
        or observed.get("url") != f"https://github.com/{repository}/pull/{number}"
        or not isinstance(observed_body, str)
        or observed_body != body
        or hashlib.sha256(observed_body.encode("utf-8")).hexdigest() != body_sha
    ):
        raise PromotionError("prepared PR recovery API read-back differs from exact repository, branch, head, body, owner, generation, or issue")
    if not isinstance(remote_branch_sha, str) or not re.fullmatch(r"[a-f0-9]{40}", remote_branch_sha) or remote_branch_sha != candidate["head_sha"]:
        raise PromotionError("prepared PR recovery remote branch SHA differs from the exact candidate head")
    return number


def bind_verified_recovery_head(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Advance only the ownership head after the caller completed strict remote read-back."""
    candidate = receipt.get("candidate")
    ownership = receipt.get("ownership")
    if not isinstance(candidate, Mapping) or not isinstance(ownership, Mapping):
        raise PromotionError("owned create recovery has no candidate ownership")
    head = candidate.get("head_sha")
    current = ownership.get("expected_head_sha")
    if not isinstance(head, str) or not re.fullmatch(r"[a-f0-9]{40}", head):
        raise PromotionError("owned create recovery candidate has no exact immutable head")
    if current not in {"0" * 40, head}:
        raise PromotionError("owned create recovery cannot normalize an arbitrary ownership head")
    if (
        receipt.get("status") not in {"prepared", "pending-review"}
        or receipt.get("action") not in {"create", "create_replacement"}
        or receipt.get("refresh_from") is not None
        or receipt.get("superseded_by") is not None
    ):
        raise PromotionError("owned create recovery cannot bind a refresh, superseded, or terminal receipt")
    updated = json.loads(json.dumps(receipt))
    updated["ownership"]["expected_head_sha"] = head
    return updated


def resolve_prepared_create_pr_readback(
    root: pathlib.Path,
    repository: str,
    receipt: Mapping[str, Any],
    helper: Any,
    *,
    source_id: str,
    scope: str,
    generation_id: str,
    registry_path: str,
    registry_bytes: int,
    registry_sha256: str,
    composition_receipt_sha256: str,
) -> tuple[int, dict[str, Any]]:
    """Read back one accepted create without regenerating or trusting CLI output."""
    candidate = receipt.get("candidate")
    ownership = receipt.get("ownership")
    if not isinstance(candidate, Mapping) or not isinstance(ownership, Mapping):
        raise PromotionError("prepared PR recovery receipt has no candidate ownership")
    action = receipt.get("action")
    if action not in {"create", "create_replacement"}:
        raise PromotionError("prepared PR recovery has an unsupported create action")
    try:
        owner = helper.owner_id(repository, source_id, scope)
        branch = helper.automation_branch(candidate, str(action))
    except Exception as exc:  # noqa: BLE001 - malformed durable identity must fail closed
        raise PromotionError("prepared PR recovery candidate ownership is invalid") from exc
    rows = gh_open_prs(root, repository)
    related_open = [
        row for row in rows
        if str(row.get("state", "")).upper() == "OPEN"
        and (
            row.get("owner_id") == owner
            or row.get("generation_id") == generation_id
            or row.get("head_ref") == branch
        )
    ]
    if len(related_open) != 1:
        raise PromotionError("prepared PR recovery found zero or multiple open owned PRs; no retry or mutation is safe")
    number = related_open[0].get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise PromotionError("prepared PR recovery list read-back has no valid PR number")
    observed = gh_pr_readback(root, repository, number)
    materializer = helper.load_materializer(root)
    remote_sha = helper.remote_ref_sha(materializer, root, "origin", f"refs/heads/{branch}")
    validate_prepared_create_pr_readback(
        receipt, rows, observed, remote_sha, helper,
        repository=repository, source_id=source_id, scope=scope,
        generation_id=generation_id, registry_path=registry_path,
        registry_bytes=registry_bytes, registry_sha256=registry_sha256,
        composition_receipt_sha256=composition_receipt_sha256,
    )
    return number, observed


def prepared_create_validation_args(repository: str, receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Build exact recovery inputs only from a validated durable candidate receipt."""
    candidate = receipt.get("candidate")
    if not isinstance(candidate, Mapping) or candidate.get("repository") != repository:
        raise PromotionError("prepared PR recovery candidate does not bind the current repository")
    for name in ("source_id", "scope", "generation_id", "registry_path", "registry_sha256", "composition_receipt_sha256"):
        if not isinstance(candidate.get(name), str) or not candidate[name]:
            raise PromotionError(f"prepared PR recovery candidate has no durable {name}")
    byte_count = candidate.get("registry_bytes")
    if isinstance(byte_count, bool) or not isinstance(byte_count, int) or byte_count < 1:
        raise PromotionError("prepared PR recovery candidate has no durable registry byte count")
    return {
        "source_id": candidate["source_id"],
        "scope": candidate["scope"],
        "generation_id": candidate["generation_id"],
        "registry_path": candidate["registry_path"],
        "registry_bytes": byte_count,
        "registry_sha256": candidate["registry_sha256"],
        "composition_receipt_sha256": candidate["composition_receipt_sha256"],
    }


def reconcile_prepared_create_pr(
    root: pathlib.Path,
    repository: str,
    receipt: Mapping[str, Any],
    helper: Any,
    *,
    source_id: str,
    scope: str,
    generation_id: str,
    registry_path: str,
    registry_bytes: int,
    registry_sha256: str,
    composition_receipt_sha256: str,
    journal_source_base_sha: str,
    observed_at: str,
    run_url: str,
    expected_state_sha: Any = STATE_EXPECTATION_UNSET,
    expected_target_main_sha: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Bind a verified create head and preserve or append its exact PR acknowledgement."""
    number, observed = resolve_prepared_create_pr_readback(
        root, repository, receipt, helper,
        source_id=source_id, scope=scope, generation_id=generation_id,
        registry_path=registry_path, registry_bytes=registry_bytes,
        registry_sha256=registry_sha256,
        composition_receipt_sha256=composition_receipt_sha256,
    )
    bound = bind_verified_recovery_head(receipt)
    try:
        updated = helper.record_pr_readback(
            bound, observed,
            observed_at=observed_at, run_url=run_url,
        )
    except helper.AdmissionError as exc:
        raise PromotionError("owned PR recovery could not preserve or bind the exact pending-review acknowledgement") from exc
    expected = json.loads(json.dumps(receipt))
    expected["ownership"]["expected_head_sha"] = receipt["candidate"]["head_sha"]
    expected["pr"] = {
        "number": number,
        "url": f"https://github.com/{repository}/pull/{number}",
        "state": "open",
        "merge_commit_sha": (
            observed.get("mergeCommit", {}).get("oid")
            if isinstance(observed.get("mergeCommit"), Mapping)
            else None
        ),
    }
    if receipt.get("status") == "prepared":
        old_acknowledgements = receipt.get("acknowledgements", [])
        new_acknowledgements = updated.get("acknowledgements", [])
        if (
            updated.get("status") != "pending-review"
            or not isinstance(old_acknowledgements, list)
            or not isinstance(new_acknowledgements, list)
            or new_acknowledgements[:len(old_acknowledgements)] != old_acknowledgements
            or len(new_acknowledgements) != len(old_acknowledgements) + 1
        ):
            raise PromotionError("prepared PR recovery did not append exactly one pending-review acknowledgement")
        expected["status"] = "pending-review"
        expected["acknowledgements"] = new_acknowledgements
        pending_acknowledgements = [
            item for item in new_acknowledgements
            if isinstance(item, Mapping) and item.get("status") == "pending-review"
        ]
        if len(pending_acknowledgements) != 1 or not helper.exact_pending_review_witness(updated):
            raise PromotionError("prepared PR recovery acknowledgement does not bind exact candidate artifact/run provenance")
    elif updated.get("status") != "pending-review" or updated.get("acknowledgements") != receipt.get("acknowledgements"):
        raise PromotionError("pending-review recovery must preserve its historical acknowledgement without duplication")
    if updated != expected:
        raise PromotionError("owned PR recovery changed evidence beyond the verified expected-head binding and PR read-back")
    if expected_target_main_sha is not None:
        assert_remote_main_sha(root, expected_target_main_sha)
    persist_journal_record(
        root, journal_source_base_sha, updated, observed_at=observed_at,
        expected_state_sha=expected_state_sha,
    )
    return updated, number


def create_pr_then_reconcile_prepared_create(
    root: pathlib.Path,
    repository: str,
    receipt: Mapping[str, Any],
    helper: Any,
    *,
    source_id: str,
    scope: str,
    generation_id: str,
    registry_path: str,
    registry_bytes: int,
    registry_sha256: str,
    composition_receipt_sha256: str,
    journal_source_base_sha: str,
    observed_at: str,
    run_url: str,
    body_path: pathlib.Path,
    expected_state_sha: Any = STATE_EXPECTATION_UNSET,
    expected_target_main_sha: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Attempt one PR create, then require authoritative read-back regardless of CLI status."""
    ownership = receipt.get("ownership")
    candidate = receipt.get("candidate")
    if not isinstance(ownership, Mapping) or not isinstance(candidate, Mapping):
        raise PromotionError("prepared PR creation has no durable owner or candidate")
    if expected_target_main_sha is not None:
        assert_remote_main_sha(root, expected_target_main_sha)
    try:
        command((
            "gh", "pr", "create", "--repo", repository, "--draft", "--base", "main",
            "--head", str(ownership.get("branch", "")), "--title", pr_title(candidate),
            "--body-file", str(body_path),
        ), root, allowed_returncodes=frozenset(range(-255, 256)))
    except (OSError, subprocess.SubprocessError, PromotionError):
        # A missing CLI result has the same safe recovery path as a nonzero
        # status: authoritative read-back either proves exact acceptance or
        # fails closed without creating another PR.
        pass
    return reconcile_prepared_create_pr(
        root, repository, receipt, helper,
        source_id=source_id, scope=scope, generation_id=generation_id,
        registry_path=registry_path, registry_bytes=registry_bytes,
        registry_sha256=registry_sha256,
        composition_receipt_sha256=composition_receipt_sha256,
        journal_source_base_sha=journal_source_base_sha,
        observed_at=observed_at, run_url=run_url,
        expected_state_sha=expected_state_sha,
        expected_target_main_sha=expected_target_main_sha,
    )


def verify_release_ci_observation(root: pathlib.Path, receipt: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Keep CI observation independent from the exact accepted PR read-back."""
    ci_state = None
    ci_blocker = None
    try:
        ci_receipt = ensure_verify_release_ci(root, receipt)
        ci_entry = ci_receipt.get("ci", {})
        if isinstance(ci_entry, Mapping):
            ci_state = ci_entry.get("state")
            ci_blocker = ci_entry.get("blocker")
    except Exception as exc:  # noqa: BLE001 - CI observation is independent of accepted PR ownership
        ci_blocker = str(exc)
    return ci_state, ci_blocker


def existing_pr_rows(
    journal: Mapping[str, Any] | None,
    github_prs: Sequence[Mapping[str, Any]],
    helper: Any,
    candidate: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], int]:
    if not isinstance(journal, Mapping):
        owned = [row for row in github_prs if row.get("owner_id") == helper.owner_id(candidate["repository"], candidate["source_id"], candidate["scope"]) and row.get("state") == "open"]
        if owned:
            raise PromotionError("open_candidate_pr_without_durable_owner_receipt: preserve it and investigate state branch")
        return [], 0
    owner = helper.owner_id(candidate["repository"], candidate["source_id"], candidate["scope"])
    records = [
        row for row in journal.get("records", [])
        if row.get("ownership", {}).get("owner_id") == owner
    ]
    by_number = {int(row.get("number", 0)): row for row in github_prs}
    by_key = {helper.candidate_key(row): row for row in journal.get("records", []) if isinstance(row, Mapping)}
    result: list[dict[str, Any]] = []
    issue_number = 0
    recovered_revision_keys: set[tuple[str, str, str, str, str, str]] = set()
    open_numbers = {
        int(row.get("number", 0)) for row in github_prs
        if row.get("state") == "open" and row.get("owner_id") == owner
    }
    for number in sorted(open_numbers):
        observed = by_number.get(number)
        if observed is None:
            raise PromotionError("owned PR is absent from authoritative GitHub read-back")
        active_records = [
            row for row in records
            if row.get("superseded_by") is None
            and row.get("status") in {"prepared", "pending-review"}
            and int(row.get("pr", {}).get("number", 0)) == number
        ]
        if not active_records:
            recoveries = [
                row for row in records
                if row.get("superseded_by") is None
                and row.get("status") == "prepared"
                and int(row.get("pr", {}).get("number", 0)) == 0
                and row.get("candidate", {}).get("generation_id") == observed.get("generation_id")
                and row.get("candidate", {}).get("registry_sha256") == candidate.get("registry_sha256")
                and row.get("candidate", {}).get("head_sha") == observed.get("head_sha")
                and row.get("ownership", {}).get("body_sha256") == observed.get("body_sha256")
                and row.get("ownership", {}).get("branch") == observed.get("head_ref")
                and observed.get("base_ref") == "main"
                and observed.get("owner_id") == owner
                and helper.body_marker(owner, str(row.get("candidate", {}).get("generation_id", ""))) in str(observed.get("body", ""))
            ]
            if len(recoveries) != 1:
                raise PromotionError("interrupted candidate PR read-back is not one exact prepared head/body")
            selected = recoveries[0]
            recovered_revision_keys.add(helper.candidate_key(selected))
            issue_number = int(selected.get("ownership", {}).get("issue_number", 0))
            result.append({
                "repository": candidate["repository"], "source_id": candidate["source_id"], "scope": candidate["scope"],
                "state": "open", "owner_id": owner, "number": number,
                "head_sha": observed.get("head_sha"), "automation_head_sha": observed.get("head_sha"),
                "body_sha256": observed.get("body_sha256"), "automation_body_sha256": observed.get("body_sha256"),
                "head_ref": observed.get("head_ref"), "base_ref": observed.get("base_ref"),
                "candidate_head_sha": selected["candidate"]["head_sha"],
                "manifest_sha256": selected["candidate"]["manifest_sha256"],
                "registry_sha256": selected["candidate"]["registry_sha256"],
                "revision_ref": helper.revision_reference(selected),
            })
            continue
        direct = [
            row for row in active_records
            if (
                observed.get("head_sha") == row.get("candidate", {}).get("head_sha")
                and observed.get("body_sha256") == row.get("ownership", {}).get("body_sha256")
                and observed.get("owner_id") == owner
                and observed.get("generation_id") == row.get("candidate", {}).get("generation_id")
                and observed.get("head_ref") == row.get("ownership", {}).get("branch")
                and observed.get("base_ref") == "main"
            )
        ]
        selected: Mapping[str, Any] | None = None
        if len(direct) == 1:
            selected = direct[0]
        elif len(direct) > 1:
            raise PromotionError("duplicate durable revisions claim the exact current owned PR head/body")
        else:
            intents = [
                row for row in active_records
                if row.get("status") == "prepared" and isinstance(row.get("refresh_from"), Mapping)
            ]
            phases: list[tuple[str, Mapping[str, Any], Mapping[str, Any]]] = []
            for intent in intents:
                predecessor = by_key.get(helper._reference_key(intent["refresh_from"]))
                if predecessor is None:
                    raise PromotionError("prepared refresh intent has no exact durable predecessor")
                if int(intent.get("pr", {}).get("number", 0)) != number:
                    continue
                normalized = dict(observed)
                normalized.update({
                    "headRefName": observed.get("head_ref"),
                    "headRefOid": observed.get("head_sha"),
                    "baseRefName": observed.get("base_ref"),
                    "state": str(observed.get("state", "")).upper(),
                })
                phase = refresh_pr_phase(intent, predecessor, normalized, helper, require_repository=False)
                phases.append((phase, intent, predecessor))
            if len(phases) != 1:
                raise PromotionError("human_head_change_or_body_change: preserve the owned PR and stop")
            phase, intent, predecessor = phases[0]
            selected = predecessor if phase in {"before-push", "after-push-before-body"} else intent
        assert selected is not None
        row_state = "open"
        issue_number = int(selected.get("ownership", {}).get("issue_number", 0))
        result.append({
            "repository": candidate["repository"], "source_id": candidate["source_id"], "scope": candidate["scope"],
            "state": row_state, "owner_id": owner, "number": number,
            "head_sha": observed.get("head_sha"), "automation_head_sha": observed.get("head_sha"),
            "body_sha256": observed.get("body_sha256"), "automation_body_sha256": observed.get("body_sha256"),
            "head_ref": observed.get("head_ref"), "base_ref": observed.get("base_ref"),
            "candidate_head_sha": selected["candidate"]["head_sha"],
            "manifest_sha256": selected["candidate"]["manifest_sha256"],
            "registry_sha256": selected["candidate"]["registry_sha256"],
            "revision_ref": helper.revision_reference(selected),
        })
    closed_numbers = {
        int(row.get("number", 0)) for row in github_prs
        if row.get("state") == "closed" and row.get("owner_id") == owner
    }
    for number in sorted(closed_numbers):
        observed = by_number.get(number)
        matches = [
            row for row in records
            if row.get("superseded_by") is None
            and row.get("status") == "closed"
            and int(row.get("pr", {}).get("number", 0)) == number
            and row.get("candidate", {}).get("head_sha") == observed.get("head_sha")
            and row.get("ownership", {}).get("body_sha256") == observed.get("body_sha256")
            and observed.get("owner_id") == owner
            and observed.get("generation_id") == row.get("candidate", {}).get("generation_id")
        ]
        if len(matches) != 1:
            raise PromotionError("closed owned PR read-back does not bind one exact durable candidate revision")
        record = matches[0]
        result.append({
            "repository": candidate["repository"], "source_id": candidate["source_id"], "scope": candidate["scope"],
            "state": "closed", "owner_id": owner, "number": number,
            "head_sha": observed.get("head_sha"), "automation_head_sha": record["candidate"]["head_sha"],
            "body_sha256": observed.get("body_sha256"), "automation_body_sha256": record["ownership"]["body_sha256"],
            "candidate_head_sha": record["candidate"]["head_sha"],
            "manifest_sha256": record["candidate"]["manifest_sha256"],
            "registry_sha256": record["candidate"]["registry_sha256"],
            "revision_ref": helper.revision_reference(record),
        })
    for record in records:
        if record.get("superseded_by") is not None or record.get("status") not in {"prepared", "pending-review"}:
            continue
        if helper.candidate_key(record) in recovered_revision_keys:
            continue
        number = int(record.get("pr", {}).get("number", 0))
        if number:
            continue
        recoveries = [
            row for row in github_prs
            if row.get("state") == "open" and row.get("owner_id") == owner
            and row.get("generation_id") == record.get("candidate", {}).get("generation_id")
            and row.get("head_sha") == record.get("candidate", {}).get("head_sha")
            and row.get("body_sha256") == record.get("ownership", {}).get("body_sha256")
        ]
        if len(recoveries) > 1:
            raise PromotionError("duplicate_creation_readback: do not retry PR creation")
        if recoveries:
            observed = recoveries[0]
            result.append({
                "repository": candidate["repository"], "source_id": candidate["source_id"], "scope": candidate["scope"],
                "state": "open", "owner_id": owner, "number": int(observed["number"]),
                "head_sha": observed.get("head_sha"), "automation_head_sha": observed.get("head_sha"),
                "body_sha256": observed.get("body_sha256"), "automation_body_sha256": observed.get("body_sha256"),
                "head_ref": observed.get("head_ref"), "base_ref": observed.get("base_ref"),
                "candidate_head_sha": record["candidate"]["head_sha"],
                "manifest_sha256": record["candidate"]["manifest_sha256"],
                "registry_sha256": record["candidate"]["registry_sha256"],
                "revision_ref": helper.revision_reference(record),
            })
    opens = [row for row in result if row["state"] == "open"]
    if len(opens) > 1:
        raise PromotionError("duplicate_open_prs: preserve all candidate branches and resolve ownership")
    return result, issue_number


def active_open_pr_rows(existing: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Separate the unique writable PR from closed archival ownership rows."""
    opened = [row for row in existing if row.get("state") == "open"]
    if len(opened) > 1:
        raise PromotionError("duplicate_open_prs: preserve all candidate branches and resolve ownership")
    return opened


def inspect_existing_pr_route(
    root: pathlib.Path,
    repository: str,
    journal: Mapping[str, Any] | None,
    existing: Sequence[Mapping[str, Any]],
    candidate: Mapping[str, Any],
    helper: Any,
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], Mapping[str, Any] | None, Mapping[str, Any]]:
    """Resolve branch action from full history but read back only its unique open PR."""
    history = list(existing)
    decision = helper.decide_existing_prs(candidate, history)
    opened = active_open_pr_rows(existing)
    active_action = decision.get("action") in {"reuse_owned", "refresh_owned"}
    if bool(opened) != active_action:
        raise PromotionError("PR ownership route disagrees with the exact open-row inventory")
    if opened and int(decision.get("pr_number", 0)) != int(opened[0]["number"]):
        raise PromotionError("PR branch decision does not bind the unique open PR")
    observed = None
    if opened:
        observed = gh_pr_readback(root, repository, int(opened[0]["number"]))
        validate_existing_pr_api_readback(observed, journal, opened, helper)
    return history, opened, observed, decision


def pr_title(candidate: Mapping[str, Any]) -> str:
    return f"Review canonical registry update: {candidate['source_id']} ({candidate['generation_id']})"





def reconcile_publication(
    root: pathlib.Path,
    receipt_path: pathlib.Path,
    *,
    publisher_reference: str | None = None,
    expected_pr_number: int | None = None,
    before_journal_write: Any | None = None,
    after_journal_write: Any | None = None,
    journal_snapshot: tuple[Mapping[str, Any], str] | None = None,
    pr_readback: Any | None = None,
) -> dict[str, Any]:
    repo = os.environ["GITHUB_REPOSITORY"]
    helper = load_module(root / "scripts/canonical_update_pr.py", "canonical_update_publication_reconcile")
    publication = load_object(receipt_path)
    source = publication.get("source_binding", {})
    if not isinstance(source, Mapping):
        raise PromotionError("#592 publication receipt has no source-binding object")
    source_sha = source.get("source_sha")
    manifest_sha = source.get("manifest_sha256")
    if publication.get("schema_version") != "datapan.registry-publication-receipt.v1":
        raise PromotionError("unsupported #592 publication receipt schema")
    if (
        not isinstance(source_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", source_sha)
        or not isinstance(manifest_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", manifest_sha)
        or source.get("repository") != repo
    ):
        raise PromotionError("#592 receipt has no exact current-repository source and manifest binding")
    if journal_snapshot is None:
        journal, state_sha = load_promotion_journal_snapshot(root)
    else:
        journal, state_sha = journal_snapshot
        if not isinstance(journal, Mapping) or not re.fullmatch(r"[a-f0-9]{40}", state_sha):
            raise PromotionError("publication recovery journal snapshot is invalid")
    if not isinstance(journal, Mapping):
        raise PromotionError("publication receipt has no matching durable promotion journal")
    manifest_candidates = [
        row for row in journal.get("records", [])
        if row.get("candidate", {}).get("manifest_sha256") == manifest_sha
    ]
    tracked, pr = select_publication_candidate(
        manifest_candidates,
        source_sha=source_sha,
        readback=pr_readback or (lambda number: gh_pr_readback(root, repo, number)),
        expected_pr_number=expected_pr_number,
    )
    run_url = f"https://github.com/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}/attempts/{os.environ['GITHUB_RUN_ATTEMPT']}"
    observed_at = dt.datetime.now(dt.timezone.utc).isoformat()
    if tracked.get("status") == "read-back-confirmed":
        # Authenticate every immutable publication identity through the
        # existing reconciliation rules, while keeping a repeated receipt a
        # true zero-write no-op.
        readback = helper.record_pr_readback(
            tracked, pr, observed_at=observed_at, run_url=run_url,
        )
        if readback != tracked:
            raise PromotionError("already-acknowledged publication PR read-back changed durable state")
        checked = helper.reconcile_huggingface_publication(
            tracked, receipt_path, observed_at=observed_at, run_url=run_url,
            publisher_reference=publisher_reference,
        )
        if checked != tracked:
            raise PromotionError("already-acknowledged publication receipt unexpectedly changed durable state")
        print(json.dumps({
            "status": "already_acknowledged",
            "source_sha": source_sha,
            "manifest_sha256": manifest_sha,
            "run_url": run_url,
            "journal_writes": 0,
        }, sort_keys=True))
        return {
            "status": "already_acknowledged",
            "source_sha": source_sha,
            "manifest_sha256": manifest_sha,
            "journal_writes": 0,
        }
    observed = helper.record_pr_readback(tracked, pr, observed_at=observed_at, run_url=run_url)
    if observed.get("pr", {}).get("state") != "merged" or observed.get("pr", {}).get("merge_commit_sha") != source_sha:
        raise PromotionError("#592 publication source is not the exact merge commit independently read from the canonical candidate PR")
    # Validate the complete receipt and immutable publication/read-back chain
    # before persisting even the intermediate live merge acknowledgement.
    updated = helper.reconcile_huggingface_publication(
        observed, receipt_path, observed_at=observed_at, run_url=run_url,
        publisher_reference=publisher_reference,
    )
    controller_sha = command(("git", "rev-parse", "HEAD"), root).stdout.strip()
    state_after_merge = state_sha
    writes = 0
    if observed != tracked:
        if before_journal_write is not None:
            before_journal_write()
        state_after_merge = persist_journal_record(
            root, controller_sha, observed, observed_at=observed_at,
            expected_state_sha=state_sha,
        )
        writes += 1
        if after_journal_write is not None:
            after_journal_write(state_after_merge)
    if updated != observed:
        if before_journal_write is not None:
            before_journal_write()
        state_after_publication = persist_journal_record(
            root, controller_sha, updated, observed_at=observed_at,
            expected_state_sha=state_after_merge,
        )
        writes += 1
        if after_journal_write is not None:
            after_journal_write(state_after_publication)
    print(json.dumps({"status": updated["status"], "source_sha": source_sha, "manifest_sha256": manifest_sha, "run_url": run_url}, sort_keys=True))
    return {
        "status": updated["status"],
        "source_sha": source_sha,
        "manifest_sha256": manifest_sha,
        "journal_writes": writes,
    }


def select_publication_candidate(
    candidates: list[Mapping[str, Any]],
    *,
    source_sha: str,
    readback: Any,
    expected_pr_number: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve #592 against live PR API state, including before hourly PR reconciliation."""
    if expected_pr_number is not None and (
        isinstance(expected_pr_number, bool)
        or not isinstance(expected_pr_number, int)
        or expected_pr_number < 1
    ):
        raise PromotionError("publication expected PR number is invalid")
    matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            raise PromotionError("promotion journal contains a malformed candidate row")
        pr_record = candidate.get("pr")
        number = pr_record.get("number") if isinstance(pr_record, Mapping) else None
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            continue
        if expected_pr_number is not None and number != expected_pr_number:
            continue
        pr = readback(number)
        merge = pr.get("mergeCommit")
        merge_sha = merge.get("oid") if isinstance(merge, Mapping) else None
        if pr.get("state") == "MERGED" and merge_sha == source_sha:
            matches.append((dict(candidate), dict(pr)))
    if len(matches) != 1:
        raise PromotionError("#592 receipt does not identify exactly one merged canonical candidate by live PR read-back")
    return matches[0]


def journal_record_for(
    journal: Mapping[str, Any] | None,
    source_id: str,
    scope: str,
    generation_id: str | None = None,
    registry_sha256: str | None = None,
    *,
    candidate_head_sha: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(journal, Mapping):
        return None
    rows = [
        row for row in journal.get("records", [])
        if isinstance(row, dict)
        and row.get("candidate", {}).get("source_id") == source_id
        and row.get("candidate", {}).get("scope") == scope
        and (generation_id is None or row.get("candidate", {}).get("generation_id") == generation_id)
        and (registry_sha256 is None or row.get("candidate", {}).get("registry_sha256") == registry_sha256)
        and (candidate_head_sha is None or row.get("candidate", {}).get("head_sha") == candidate_head_sha)
    ]
    if candidate_head_sha is not None:
        if len(rows) > 1:
            raise PromotionError("promotion journal has duplicate exact source revision entries")
        return rows[0] if rows else None
    if registry_sha256 is not None and len(rows) > 1:
        active = [row for row in rows if row.get("superseded_by") is None]
        if len(active) == 1:
            return active[0]
        raise PromotionError("promotion journal payload lookup is ambiguous; exact candidate head is required")
    if registry_sha256 is not None and rows:
        active = [row for row in rows if row.get("superseded_by") is None]
        if len(active) == 1:
            return active[0]
        if len(active) > 1:
            raise PromotionError("promotion journal payload lookup is ambiguous; exact candidate head is required")
        return rows[-1]
    if generation_id is not None and registry_sha256 is None and len(rows) > 1:
        raise PromotionError("promotion journal revision lookup requires the exact registry payload digest")
    return rows[-1] if rows else None
