"""Rebuild a verified-only candidate, land atomically, and dispatch publication."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
import uuid
import zipfile

import atomic_output


SHADOW = "catalogue-reconcile-shadow.yml"
VERIFY = "verify-release.yml"
PUBLISH = "huggingface-distribution.yml"
ACK = "canonical-update-publication-ack.yml"
PROMOTE = "catalogue-verified-promotion.yml"
PUBLISH_STEPS = {"Publish two-phase immutable distribution", "Verify published pointer anonymously"}
REGISTRY = "data/data-go-kr.registry.json"
HUGGINGFACE_POINTER_VERSION = "https://huggingface.co/datasets/StatPan/datapan-registry/spec/v1"
POINTER_VERSION_PREFIXES = (
    f"version {HUGGINGFACE_POINTER_VERSION}\n".encode("ascii"),
    b"version https://git-lfs.github.com/spec/v1\n",
)
ACK_PREFIX = "refs/heads/automation/catalogue-ack/"
BRANCH_PREFIX = "automation/catalogue-verified/"
TRAILER = "Catalogue-observation"
REPOSITORY = "StatPan/datapan-registry"
HEX = re.compile(r"[0-9a-f]{64}")
SHA = re.compile(r"[0-9a-f]{40}")


class GateError(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise GateError(reason)


def command(*args, binary=False, timeout=120, env=None):
    return subprocess.check_output(args, text=not binary, timeout=timeout, env=env)


def git(*args, raw_history=False, **kwargs):
    if raw_history:
        # Neither replacement objects nor legacy grafts may supply landing evidence.
        return command("git", "--no-replace-objects", "-c", "advice.graftFileDeprecated=false", *args,
                       env={**os.environ, "GIT_GRAFT_FILE": os.devnull}, **kwargs)

    return command("git", *args, **kwargs)


def api(path, *args):
    return json.loads(command("gh", "api", f"repos/{REPOSITORY}/{path}", *args))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def commit_trailers(sha):
    message = git("show", "-s", "--format=%B", sha)
    return dict(re.findall(r"^(Catalogue-[a-z-]+): ([0-9a-f]+)$", message, re.M))


def exact_run(run_id, workflow, *, branch, event, sha=None):
    require(type(run_id) is int and run_id > 0, "invalid_workflow_run_id")
    run = api(f"actions/runs/{run_id}")
    require(run.get("path") == f".github/workflows/{workflow}" and run.get("event") == event
            and run.get("head_branch") == branch and (sha is None or run.get("head_sha") == sha)
            and (run.get("repository") or {}).get("full_name") == REPOSITORY
            and (run.get("head_repository") or {}).get("full_name") == REPOSITORY,
            "workflow_run_identity_mismatch")
    return run


def read_shadow(run_id, attempt, *, dry_branch=None):
    branch = dry_branch or "main"
    event = "workflow_dispatch"
    initial = exact_run(run_id, SHADOW, branch=branch, event=event)
    if not dry_branch:
        require(re.fullmatch(r"Catalogue [1-9][0-9]* / resume (?:0|[1-9][0-9]*)", initial["display_title"]),
                "not_an_automated_reconcile_run")
    eligible = {"success", "failure"} if dry_branch else {"success"}
    require(initial.get("conclusion") in eligible and initial.get("run_attempt") == attempt,
            "reconcile_run_not_successful")
    records = api(f"actions/runs/{run_id}/artifacts?per_page=100")
    require(records["total_count"] < 100, "ambiguous_reconcile_artifacts")
    matches = [item for item in records["artifacts"] if item["name"] == f"catalogue-shadow-{run_id}-{attempt}"
               and not item["expired"]]
    require(len(matches) == 1, "reconcile_artifact_missing_or_ambiguous")
    artifact = matches[0]
    require(0 < artifact["size_in_bytes"] <= 128 * 1024 * 1024, "reconcile_artifact_too_large")
    data = command("gh", "api", f"repos/{REPOSITORY}/actions/artifacts/{artifact['id']}/zip", binary=True)
    require(len(data) == artifact["size_in_bytes"] and artifact.get("digest") == f"sha256:{digest(data)}",
            "reconcile_artifact_digest_mismatch")
    after = exact_run(run_id, SHADOW, branch=branch, event=event, sha=initial["head_sha"])
    require(after["run_attempt"] == attempt and after["conclusion"] == initial["conclusion"], "reconcile_attempt_changed")
    return zipfile.ZipFile(io.BytesIO(data)), initial["head_sha"]


def member(archive, name, limit):
    matches = [item for item in archive.infolist() if item.filename == name]
    require(len(matches) == 1 and not stat.S_ISLNK(matches[0].external_attr >> 16)
            and 0 < matches[0].file_size <= limit, "invalid_reconcile_member")
    return archive.read(matches[0])


def check_fresh(instant, now):
    value = dt.datetime.fromisoformat(instant)
    require(value.tzinfo and now - dt.timedelta(hours=24) <= value <= now, "row_verification_expired")


def observation_id(archive):
    report = json.loads(member(archive, "evidence.json", 16 << 20))
    identity = report["key"]["observation_id"]
    require(isinstance(identity, str) and HEX.fullmatch(identity), "invalid_reconcile_observation")
    return identity


def compose(archive, baseline, now):
    shadow = importlib.import_module("reconcile-catalogue-shadow")
    canonical = shadow.rows_by_id(json.loads(baseline))
    report = json.loads(member(archive, "evidence.json", 16 << 20))
    patch = json.loads(member(archive, "promotion-diff.json", 16 << 20))
    identity = report["key"]["observation_id"]
    require(isinstance(identity, str) and HEX.fullmatch(identity)
            and report["key"]["policy"] == shadow.POLICY, "invalid_reconcile_policy_or_observation")
    require(report["list_integrity"] == "count_matched" and report["list_completeness"] != "incomplete",
            "incomplete_reconcile_input")
    require(set(patch) == {key for key, row in report["per_id"].items() if row["disposition"] == "verified_update"}
            and len(patch) == report["promotion_rows"], "promotion_diff_not_verified_only")
    if not patch:
        return identity, None, {}
    candidate_bytes = member(archive, "candidate.registry.json", 256 << 20)
    require(digest(candidate_bytes) == report["candidate_sha256"], "candidate_digest_mismatch")
    candidate = shadow.rows_by_id(json.loads(candidate_bytes))
    if digest(baseline) == report["key"]["canonical_sha256"]:
        require(not (canonical.keys() - candidate.keys()) and set(patch) == {
            key for key, row in candidate.items() if row != canonical.get(key)}, "held_or_unverified_row_changed")
    pins = shadow.documented_operations()
    new_rows = {}
    seoul_owner = shadow.seoul.DECLARATION["subject"]["portal_dataset_id"]
    seoul_transition = False
    for key, row in patch.items():
        selected = report["per_id"][key]
        require(selected["list_diff"] in {"added", "changed"} and selected["detail_kind"] in {"rest", "link"}
                and selected["detail_sha256"] == row["detail"] and selected["verified_at"] == row["verified_at"],
                "promotion_evidence_binding_mismatch")
        check_fresh(row["verified_at"], now)
        address = row["detail"]
        require(HEX.fullmatch(address), "invalid_detail_digest")
        detail = member(archive, f"details/{address}.json", 8 << 20)
        record = json.loads(detail)
        require(digest(detail) == address and record["identity"] == key and record["verified_at"] == row["verified_at"]
                and record["detail"]["kind"] == selected["detail_kind"], "detail_digest_or_identity_mismatch")
        prior = canonical.get(key)
        previous_digest = digest(shadow.encode(prior)) if prior is not None else None
        replacement = candidate[key]
        require(digest(shadow.encode(replacement)) == row["after"], "proposed_row_digest_mismatch")
        try:
            shadow.check_documented_operations(replacement, pins)
        except shadow.Unverified as exc:
            raise GateError(str(exc)) from exc
        if key == seoul_owner:
            seoul_transition = True
            native = record["detail"]
            require(native["kind"] == "link" and native.get("urls") == [shadow.reviewed_seoul_target("OA-109")]
                    and all(isinstance(native.get(field), str) and HEX.fullmatch(native[field])
                            for field in ("catalog_sha256", "page_sha256", "resolver_sha256")),
                    "reviewed_seoul_resolver_binding_mismatch")
            try:
                shadow.validate_reviewed_seoul_owners(canonical, legacy=True)
                require(prior is not None and shadow.apply_reviewed_seoul_transition(prior) == replacement,
                        "reviewed_seoul_transition_mismatch")
            except shadow.Unverified as exc:
                raise GateError(str(exc)) from exc
        if replacement == prior:
            continue
        require(previous_digest == row["before"], "stale_base_conflicting_row")
        new_rows[key] = replacement
    if seoul_transition:
        try:
            # Check the actual post-promotion owners, even when the Seoul row
            # already matches the candidate because the base advanced.
            shadow.validate_reviewed_seoul_owners({**canonical, **new_rows}, legacy=False)
        except shadow.Unverified as exc:
            raise GateError(str(exc)) from exc
    if not new_rows:
        return identity, None, {}
    canonical.update(new_rows)
    return identity, (json.dumps(list(canonical.values()), ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(), {key: patch[key] for key in new_rows}


def dispatch(workflow, ref, inputs):
    args = ["-X", "POST", "-H", "X-GitHub-Api-Version: 2026-03-10", "-f", f"ref={ref}"]
    for name, value in inputs.items():
        args.extend(("-F" if value in {"true", "false"} else "-f", f"inputs[{name}]={value}"))
    response = api(f"actions/workflows/{workflow}/dispatches", *args)
    run_id = response.get("workflow_run_id")
    require(type(run_id) is int and run_id > 0, "workflow_dispatch_identity_missing")
    return run_id


def exact_release_check(branch, sha):
    runs = api(f"actions/workflows/{VERIFY}/runs", "-X", "GET", "-f", f"branch={branch}",
               "-f", f"head_sha={sha}", "-f", "event=workflow_dispatch")["workflow_runs"]
    run_id = runs[0]["id"] if runs else dispatch(VERIFY, branch, {"expected_head_sha": sha})
    deadline = time.monotonic() + 50 * 60
    while time.monotonic() < deadline:
        run = exact_run(run_id, VERIFY, branch=branch, event="workflow_dispatch", sha=sha)
        if run.get("status") == "completed":
            require(run.get("conclusion") == "success", "exact_release_validation_failed")
            jobs = api(f"actions/runs/{run_id}/attempts/{run['run_attempt']}/jobs")["jobs"]
            conclusions = {item["name"]: item["conclusion"] for item in jobs}
            require(all(conclusions.get(name) == "success" for name in ("verify-fast", "verify", "Diagnostic candidate (pre-distribution)")),
                    "exact_release_jobs_incomplete")
            return
        time.sleep(30)
    raise GateError("exact_release_validation_timeout")


def remote_tip(ref="refs/heads/main"):
    value = git("ls-remote", "--refs", "origin", ref).split()
    require(not value or (len(value) == 2 and value[1] == ref and SHA.fullmatch(value[0])), "invalid_remote_ref")
    return value[0] if value else None


def dispatch_ack(run):
    run_id, attempt = run["id"], run["run_attempt"]
    marker = f"Catalogue ack {run_id} / attempt {attempt}"
    rows = api(f"actions/workflows/{ACK}/runs", "-X", "GET", "-f", "branch=main",
               "-f", "event=workflow_dispatch", "-F", "per_page=100")["workflow_runs"]
    if not any(row["display_title"] == marker and row["status"] != "completed" for row in rows):
        dispatch(ACK, "main", {"publisher_run": str(run_id), "publisher_attempt": str(attempt)})


def readback_completed(run):
    jobs = api(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs")["jobs"]
    validate = [job for job in jobs if job["name"] == "validate"]
    require(len(validate) == 1, "publisher_validate_job_ambiguous")
    succeeded = {step["name"] for step in validate[0]["steps"] if step["conclusion"] == "success"}
    return PUBLISH_STEPS <= succeeded


def current_catalogue_source():
    return git("log", "--first-parent", "-1", "--format=%H", f"--grep=^{TRAILER}: ", "origin/main").strip()


def superseded_by_newer_publication(source, controller, runs):
    if source == controller:
        return False
    newer = {line.strip() for line in git("rev-list", "--first-parent", f"{source}..{controller}").splitlines() if line.strip()}
    if not newer:
        return False
    markers = {f"Catalogue publication {sha}" for sha in newer}
    for item in runs:
        if item.get("status") != "completed" or item.get("event") != "workflow_dispatch":
            continue
        if item.get("head_sha") not in newer and item.get("display_title") not in markers:
            continue
        run = exact_run(item["id"], PUBLISH, branch="main", event="workflow_dispatch", sha=item["head_sha"])
        if run["status"] == "completed" and readback_completed(run):
            return True
    return False


def prior_publication_satisfied(source, controller):
    """An unacknowledged source is complete once a newer publication is read back."""
    if remote_tip(ACK_PREFIX + source):
        return True
    runs = api(f"actions/workflows/{PUBLISH}/runs", "-X", "GET", "-f", "branch=main", "-F", "per_page=100")["workflow_runs"]
    return superseded_by_newer_publication(source, controller, runs)


def wait_for_prior_publication(source, controller):
    if prior_publication_satisfied(source, controller):
        return
    dispatch(PROMOTE, "main", {})
    await_publication_ack(source)


def publish_pending():
    git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    controller = git("rev-parse", "origin/main").strip()
    source = current_catalogue_source()
    if not source or remote_tip(ACK_PREFIX + source):
        return False
    require(SHA.fullmatch(source) and "Catalogue-manifest" in commit_trailers(source), "pending_promotion_identity_invalid")
    marker = f"Catalogue publication {source}"
    runs = api(f"actions/workflows/{PUBLISH}/runs", "-X", "GET", "-f", "branch=main", "-F", "per_page=100")["workflow_runs"]
    if source != controller and superseded_by_newer_publication(source, controller, runs):
        return False
    prior = next((item for item in runs if item["display_title"] == marker), None)
    if prior:
        run = exact_run(prior["id"], PUBLISH, branch="main", event="workflow_dispatch", sha=prior["head_sha"])
        if run["status"] != "completed":
            return True
        if run["conclusion"] == "success" or readback_completed(run):
            dispatch_ack(run)  # never replay an already read-back HF publication
            return True
        fresh_failure = dt.datetime.fromisoformat(run["updated_at"]) > dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=30)
        require(not fresh_failure, "catalogue_publication_failed")
    dispatch(PUBLISH, "main", {"workflow_sha": controller, "source_sha": source, "publish": "true",
                               "catalogue_promotion": "true"})
    return True


def land(base, head):
    """Return False only when a newer main demonstrably excludes the candidate."""
    def history(*args):
        return git(*args, raw_history=True)

    require(SHA.fullmatch(base) and SHA.fullmatch(head), "candidate_landing_identity_invalid")
    metadata = history("show", "-s", "--format=%H %T %P", head).split()
    require(len(metadata) >= 2 and metadata[0] == head and SHA.fullmatch(metadata[1]),
            "candidate_landing_identity_invalid")
    require(metadata[2:] == [base], "candidate_parent_mismatch")
    try:
        history("push", "origin", f"{head}:refs/heads/main")
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        pass  # A failed response does not prove the ref update failed.

    ambiguous = "canonical_fast_forward_ambiguous"
    try:
        # FETCH_HEAD and remote-tracking refs can be overwritten by unrelated
        # fetches. Pin this attempt's main before inspecting its history.
        observed = f"refs/catalogue-landing/{uuid.uuid4().hex}/observed-main"
        try:
            history("fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin",
                    f"refs/heads/main:{observed}")
            actual = history("rev-parse", "--verify", f"{observed}^{{commit}}").strip()
        finally:
            history("update-ref", "--no-deref", "-d", observed)
        require(SHA.fullmatch(actual), ambiguous)
        if actual == base:
            raise GateError("canonical_fast_forward_rejected")
        chain = history("rev-list", "--first-parent", "--max-count=512", f"{base}..{actual}").split()
        require(chain and chain[0] == actual and all(SHA.fullmatch(sha) for sha in chain), ambiguous)
        if head in chain:
            require(history("show", "-s", "--format=%H %T %P", head).split() == metadata, ambiguous)
            return True

        # A bounded scan may end before the base. A merge can also include the
        # candidate only through a side parent; neither permits another write.
        require(history("rev-parse", "--verify", f"{chain[-1]}^1").strip() == base, ambiguous)
        shallow = history("rev-parse", "--is-shallow-repository").strip()
        require(shallow in {"true", "false"}, ambiguous)
        if shallow == "true":
            # Release preparation may shallow-fetch an unrelated fixture.
            # Reject only when main's ancestry has an incomplete root.
            shallow_file = history("rev-parse", "--git-path", "shallow").strip()
            boundaries = Path(shallow_file).read_text().split()
            roots = history("rev-list", "--max-parents=0", "--max-count=513", actual).split()
            require(boundaries and 0 < len(roots) <= 512
                    and all(SHA.fullmatch(sha) for sha in boundaries + roots)
                    and set(roots).isdisjoint(boundaries), ambiguous)
        try:
            history("merge-base", "--is-ancestor", head, actual)
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 1:
                return False  # A different first-parent successor won the non-force race.
            raise
        raise GateError(ambiguous)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise GateError(ambiguous) from exc


def audit_pr(branch, holds, identity, sha, counts):
    prs = api("pulls", "-X", "GET", "-f", f"head=StatPan:{branch}", "-f", "base=main", "-f", "state=all")
    require(len(prs) <= 1, "promotion_pr_ambiguous")
    if prs:
        require(prs[0]["state"] == "open" and prs[0]["head"]["sha"] == sha, "promotion_pr_identity_mismatch")
        return prs[0]["number"]
    body = (f"Verified-only data.go.kr promotion for observation `{identity}`.\n\n"
            f"Candidate `{sha}`; exact full release CI is required before a non-force fast-forward.\n\n"
            + promotion_summary(counts, "Candidate rows") + "\n\n"
            + holds + "\n🤖 Generated with [Claude Code](https://claude.com/claude-code)")
    pr = api("pulls", "-X", "POST", "-f", f"head={branch}", "-f", "base=main",
             "-f", "title=Promote verified data.go.kr catalogue deltas", "-f", f"body={body}")
    require(pr["head"]["sha"] == sha, "created_promotion_pr_head_mismatch")
    return pr["number"]


def _materializer():
    return importlib.import_module("materialize-canonical-registry")


def registry_pointer_bytes(payload_sha256, payload_bytes):
    require(HEX.fullmatch(str(payload_sha256)) and type(payload_bytes) is int and payload_bytes > 0,
            "candidate_registry_pointer_identity_invalid")
    return (
        f"version {HUGGINGFACE_POINTER_VERSION}\n"
        f"oid sha256:{payload_sha256}\n"
        f"size {payload_bytes}\n"
    ).encode("ascii")


def update_policy_preparation_revision(revision, registry_sha256):
    require(SHA.fullmatch(str(revision)), "huggingface_candidate_revision_invalid")
    require(HEX.fullmatch(str(registry_sha256)), "candidate_registry_policy_digest_invalid")
    policy_path = Path("policy/registry-distribution.json")
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    canonical = policy.get("canonical_registry")
    backend = policy.get("preparation_backend")
    require(
        isinstance(canonical, dict)
        and canonical.get("provider") == "huggingface-dataset"
        and canonical.get("repository") == REPOSITORY
        and canonical.get("path") == REGISTRY,
        "policy_canonical_registry_invalid",
    )
    require(
        isinstance(backend, dict)
        and backend.get("provider") == "huggingface-dataset"
        and backend.get("repository") == REPOSITORY
        and backend.get("path") == REGISTRY,
        "policy_preparation_backend_invalid",
    )
    canonical["revision"] = revision
    canonical["manifest_sha256"] = registry_sha256
    backend["revision"] = revision
    atomic_output.atomic_write(policy_path, (json.dumps(policy, ensure_ascii=False, indent=2) + "\n").encode())


def upload_candidate_to_hf(path=None, *, repository=REPOSITORY, token=None, api=None, operation_factory=None, materializer=None):
    """Upload one verified candidate blob to an immutable HF commit and publicly read it back."""
    candidate_path = path or Path(REGISTRY)
    payload = candidate_path.read_bytes()
    require(len(payload) > 1024 and not any(payload.startswith(prefix) for prefix in POINTER_VERSION_PREFIXES),
            "candidate_registry_unmaterialized")
    payload_sha, payload_bytes = digest(payload), len(payload)
    token = os.environ.get("HF_TOKEN", "") if token is None else token
    require(bool(token), "huggingface_token_missing")
    operation_factory = operation_factory or _hf_operation_factory()
    if api is None:
        try:
            from huggingface_hub import HfApi
        except ImportError as exc:
            raise GateError("huggingface_hub_required") from exc
        api = HfApi(token=token)
    revision = None
    try:
        info = api.repo_info(repo_id=repository, repo_type="dataset", revision="main", files_metadata=True)
        for sibling in getattr(info, "siblings", None) or []:
            if getattr(sibling, "rfilename", None) != REGISTRY or getattr(sibling, "size", None) != payload_bytes:
                continue
            lfs = getattr(sibling, "lfs", None)
            if isinstance(lfs, dict):
                observed_sha = lfs.get("sha256") or str(lfs.get("oid", "")).removeprefix("sha256:")
            else:
                observed_sha = getattr(lfs, "sha256", None)
            if observed_sha == payload_sha:
                observed_revision = str(getattr(info, "sha", ""))
                if SHA.fullmatch(observed_revision) and observed_revision != "0" * 40:
                    revision = observed_revision
                break
    except Exception:  # noqa: BLE001 - metadata reuse is optional; upload still verifies the blob.
        revision = None
    if revision is None:
        operation = operation_factory(path_in_repo=REGISTRY, path_or_fileobj=str(candidate_path))
        try:
            commit = api.create_commit(
                repo_id=repository,
                repo_type="dataset",
                operations=[operation],
                commit_message=f"Stage verified registry candidate {payload_sha}",
                revision="main",
            )
        except Exception as exc:  # noqa: BLE001 - do not leak credentials or remote response bodies.
            raise GateError("huggingface_candidate_upload_failed") from exc
        revision = str(getattr(commit, "oid", ""))
    require(SHA.fullmatch(revision) and revision != "0" * 40, "huggingface_candidate_revision_invalid")

    module = materializer or _materializer()
    with tempfile.TemporaryDirectory(prefix="datapan-hf-candidate-") as raw:
        target = Path(raw) / "registry.json"
        try:
            module.download(module.huggingface_url(repository, revision, REGISTRY), target)
        except module.AvailabilityError as exc:
            raise GateError("huggingface_candidate_readback_unavailable") from exc
        try:
            module.validate(target, payload_bytes, payload_sha)
        except module.IntegrityError as exc:
            raise GateError("huggingface_candidate_readback_mismatch") from exc
    result = {
        "status": "uploaded", "provider": "huggingface-dataset", "repository": repository,
        "revision": revision, "path": REGISTRY, "bytes": payload_bytes, "sha256": payload_sha,
        "readback": "anonymous_hf_resolve_sha256_verified",
    }
    print(json.dumps(result, sort_keys=True), flush=True)
    return revision


def _hf_operation_factory():
    try:
        from huggingface_hub import CommitOperationAdd
    except ImportError as exc:
        raise GateError("huggingface_hub_required") from exc
    return CommitOperationAdd


def stage_registry_pointer(payload_path=None):
    """Stage only the manifest-bound small pointer blob, never the materialized payload."""
    candidate_path = payload_path or Path(REGISTRY)
    payload = candidate_path.read_bytes()
    require(len(payload) > 1024 and not any(payload.startswith(prefix) for prefix in POINTER_VERSION_PREFIXES),
            "candidate_registry_unmaterialized")
    payload_sha, payload_bytes = digest(payload), len(payload)
    manifest = json.loads(Path("manifest.json").read_text(encoding="utf-8"))
    records = [row for row in manifest.get("artifacts", []) if isinstance(row, dict) and row.get("path") == REGISTRY]
    require(
        len(records) == 1 and records[0].get("sha256") == payload_sha and records[0].get("bytes") == payload_bytes,
        "candidate_registry_manifest_mismatch",
    )
    pointer = registry_pointer_bytes(payload_sha, payload_bytes)
    blob = subprocess.check_output(["git", "hash-object", "-w", "--stdin"], input=pointer).decode("ascii").strip()
    require(SHA.fullmatch(blob), "candidate_registry_pointer_blob_invalid")
    git("update-index", "--cacheinfo", "100644", blob, REGISTRY)
    return pointer


def stage_generated():
    changed = git("diff", "HEAD", "--name-only", "-z").split("\0")[:-1]
    untracked = git("ls-files", "--others", "--exclude-standard", "-z").split("\0")[:-1]
    unexpected = [path for path in changed + untracked if not (path == REGISTRY or path in {"manifest.json", "README.md", "policy/registry-distribution.json", "policy/data-go-kr-operation-denominator-expectation.json", "fixtures/source-provenance/regional-baseline-v0-pin.json", "data/health-coverage-inventory.json"}
                or path.startswith(("docs/", "reports/", "examples/", "drafts/operation-assertion-policies/", "fixtures/operation-assertion-policies/")))]
    require(not unexpected, f"unexpected_generated_file: {unexpected[:10]!r}")
    staged = [path for path in changed + untracked if path != REGISTRY]
    if staged:
        git("add", "-A", "--", *staged)
    if REGISTRY in changed:
        stage_registry_pointer()


def build_commit(parent, message, stamp):
    tree = git("write-tree").strip()
    args = ["git", "commit-tree", tree, "-p", parent, "-m", message]
    return subprocess.check_output(args, text=True, env={**os.environ,
        "GIT_AUTHOR_NAME": "github-actions[bot]", "GIT_COMMITTER_NAME": "github-actions[bot]",
        "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
        "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
        "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}).strip()


def prepare_release(base, stamp, identity, output, cli=None, *, slice_id=None, preparation_revision=None):
    """Regenerate all evidence and commit the single verified candidate tree."""
    helper = importlib.import_module("refresh-canonical-snapshot-evidence")
    fixture = "1a3088f64c0ff00fbf31e0e28cb37e3fc3d7dc07"
    if subprocess.run(["git", "cat-file", "-e", f"{fixture}^{{commit}}"], capture_output=True).returncode:
        git("fetch", "--no-tags", "--depth=1", "origin", fixture)
    cli = Path(cli) if cli else output / "datapan-cli"
    if not cli.exists():
        cli.mkdir()
        command("git", "-C", str(cli), "init", "-q")
        command("git", "-C", str(cli), "fetch", "--depth=1", "https://github.com/StatPan/datapan-cli.git",
                helper.pinned_cli_revision(Path.cwd()), timeout=180)
        command("git", "-C", str(cli), "checkout", "--detach", "FETCH_HEAD")
    from canonical_update_pr import update_registry_manifest_artifact

    registry = Path(REGISTRY)
    registry_sha256 = digest(registry.read_bytes())
    if preparation_revision is not None:
        update_policy_preparation_revision(preparation_revision, registry_sha256)
    update_registry_manifest_artifact(Path.cwd(), registry, registry.stat().st_size, registry_sha256)
    helper.run_source_refresh(repository_root=Path.cwd(), datapan_cli=cli, registry=registry,
                              verification=Path("reports/latest-verification.json"),
                              previous_registry=Path(".datapan/catalogue-release-baseline.json"), stable_generated_at=stamp)
    command("python", "scripts/operation_document_evidence.py", "--reconcile", "--preserve-prior-queue", timeout=360)
    command("python", "scripts/generate-operation-assertion-policies.py")
    # Scratch regeneration copies tracked paths only; include new source evidence.
    stage_generated()
    subprocess.run(["make", "regen"], check=True, timeout=1000)
    command(
        "python", "scripts/generate-health-coverage-inventory.py",
        "--write", "--assert-gates", "--registry-recorded-at", stamp,
    )
    stage_generated()
    subprocess.run(["make", "verify-fast"], check=True, timeout=360)
    manifest = Path("manifest.json").read_bytes()
    attribution = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
    # Exact workflow_dispatch validation is unaffected by the push/PR skip token.
    slice_trailer = f"Catalogue-slice: {slice_id}\n" if slice_id else ""
    message = ("data: promote verified data.go.kr catalogue deltas [skip ci]\n\n"
               f"{TRAILER}: {identity}\n{slice_trailer}Catalogue-manifest: {digest(manifest)}\n\n{attribution}")
    head = build_commit(base, message, stamp)
    if preparation_revision is not None:
        committed_policy = json.loads(git("show", f"{head}:policy/registry-distribution.json"))
        committed_backend = committed_policy.get("preparation_backend")
        committed_canonical = committed_policy.get("canonical_registry")
        require(
            isinstance(committed_backend, dict)
            and committed_backend.get("provider") == "huggingface-dataset"
            and committed_backend.get("revision") == preparation_revision
            and isinstance(committed_canonical, dict)
            and committed_canonical.get("provider") == "huggingface-dataset"
            and committed_canonical.get("revision") == preparation_revision
            and committed_canonical.get("manifest_sha256") == registry_sha256,
            "candidate_hf_preparation_policy_mismatch",
        )
    return head, manifest


def dry_prepare(archive, output):
    base = git("rev-parse", "HEAD").strip()
    baseline = Path(REGISTRY).read_bytes()
    identity, candidate, _ = compose(archive, baseline, dt.datetime.now(dt.timezone.utc))
    reports = {name: member(archive, name, limit) for name, limit in (
        ("evidence.json", 16 << 20), ("promotion-diff.json", 16 << 20), ("holds.md", 1 << 20))}
    report = json.loads(reports["evidence.json"])
    # Keep the producer's candidate bound to its reports, even on replay into
    # an output directory which still contains an older candidate.
    if "candidate_sha256" in report:
        reports["candidate.registry.json"] = member(archive, "candidate.registry.json", 256 << 20)
        require(digest(reports["candidate.registry.json"]) == report["candidate_sha256"], "candidate_digest_mismatch")
    if candidate is not None:
        # Regeneration changes the index, registry and many tracked files. A killed
        # dry run must not turn its own candidate into the next retry's baseline.
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp).resolve()
            checkout = scratch / "registry"
            git("clone", "--quiet", "--shared", "--no-checkout", ".", str(checkout))
            with contextlib.chdir(checkout):
                git("checkout", "--quiet", "--detach", base)
                Path(".datapan").mkdir(exist_ok=True)
                Path(".datapan/catalogue-release-baseline.json").write_bytes(baseline)
                Path(REGISTRY).write_bytes(candidate)
                head, manifest = prepare_release(base, report["observation"]["observed_at"], identity, scratch)
                for name, diff in (("release-diff-stat.txt", "--stat"), ("release-diff-numstat.txt", "--numstat")):
                    reports[name] = git("diff", diff, base, head).encode()
                reports["release-sha256.txt"] = (
                    f"{digest(manifest)}  manifest.json\n{digest(candidate)}  {REGISTRY}\n".encode())

    def read_detail(address):
        return member(archive, f"details/{address}.json", 8 << 20)

    atomic_output.publish_catalogue(output, reports, read_detail=read_detail)
    if candidate is not None:
        print(f"Dry release candidate {head}; no remote candidate or canonical ref written", flush=True)


def promotion_counts(report, patch):
    return {kind: sum(report["per_id"][key]["list_diff"] == kind for key in patch)
            for kind in ("added", "changed")} | {
                "verified": len(patch), "holds": report["dispositions"].get("needs_review", 0),
                "pending": report["pending"],
            }


def promotion_summary(counts, label):
    return f"{label}: " + ", ".join(f"{key}={value}" for key, value in counts.items())


def report_landed(counts):
    line = promotion_summary(counts, "Promoted rows (verified fast-forward)")
    print(line, flush=True)
    if counts["holds"]:
        print(f"::warning::{counts['holds']} catalogue rows held; inspect the reconcile report or audit PR.", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write(f"### Catalogue promotion\n\n{line}\n")


def continue_reconcile(report, run):
    if not report["pending"]:
        return
    if report.get("pending_unchanged"):
        print("::warning::Catalogue continuation made no progress; the pending set is unchanged.", flush=True)
        return
    if report["http_429"] or report["stop_reason"] not in {None, "wall_time"}:
        print("::warning::Catalogue reconciliation stopped on upstream throttling or failure rate; inspect the checkpoint.", flush=True)
        return
    if report["list_completeness"] == "incomplete":
        print("::warning::Incomplete upstream observation; no continuation was attempted.", flush=True)
        return
    collector = report["observation"]["producer_run_id"]
    marker = f"Catalogue {collector} / resume {run}"
    # Count Actions runs, not requests. Include yesterday to deduplicate a
    # handoff retried just across UTC midnight.
    today = dt.datetime.now(dt.timezone.utc).date()
    rows = api(f"actions/workflows/{SHADOW}/runs", "-X", "GET", "-f", "branch=main",
               "-f", "event=workflow_dispatch", "-F", "per_page=100",
               "-f", f"created=>={today - dt.timedelta(days=1)}")
    require(rows["total_count"] <= len(rows["workflow_runs"]), "continuation_history_incomplete")
    continuations = [row for row in rows["workflow_runs"]
                     if re.fullmatch(r"Catalogue [1-9][0-9]* / resume [1-9][0-9]*", row["display_title"])]
    if any(row["display_title"] == marker and (row["status"] != "completed" or row["conclusion"] == "success")
           for row in continuations):
        return
    if sum(dt.datetime.fromisoformat(row["created_at"]).date() == today for row in continuations) >= 8:
        print("::warning::UTC-day continuation limit reached; pending rows remain in the checkpoint.", flush=True)
        return
    dispatch(SHADOW, "main", {"collector_run": collector, "resume_dry_run": str(run),
                              "previous_shadow_run": str(run)})


def recover_landed():
    """Resume a durable slice from its existing commit, receipt ref and artifact."""
    source = current_catalogue_source()
    if not source or not remote_tip(ACK_PREFIX + source):
        return
    slice_id = commit_trailers(source).get("Catalogue-slice", "")
    if not re.fullmatch(r"[1-9][0-9]{6,}", slice_id):
        return  # legacy promotion without a continuation checkpoint
    run, attempt = int(slice_id[:-6]), int(slice_id[-6:])
    published_at = dt.datetime.fromisoformat(git("show", "-s", "--format=%aI", source).strip())
    if dt.datetime.now(dt.timezone.utc) - published_at >= dt.timedelta(days=1):
        return  # do not restart the workflow against an obsolete observation
    archive, _ = read_shadow(run, attempt)
    with archive:
        report = json.loads(member(archive, "evidence.json", 16 << 20))
        require(observation_id(archive) == commit_trailers(source)[TRAILER], "landed_slice_observation_mismatch")
        continue_reconcile(report, run)


def await_publication_ack(source):
    deadline = time.monotonic() + 40 * 60
    while time.monotonic() < deadline:
        if remote_tip(ACK_PREFIX + source):
            return
        time.sleep(20)
    raise GateError("catalogue_publication_ack_timeout")


def promote(run, attempt, output):
    archive, producer_sha = read_shadow(run, attempt)
    with archive:
        manifest_at_reconcile = json.loads(git("show", f"{producer_sha}:manifest.json"))
        release_rows = [item for item in manifest_at_reconcile["artifacts"] if item["path"] == REGISTRY]
        report = json.loads(member(archive, "evidence.json", 16 << 20))
        require(len(release_rows) == 1 and release_rows[0]["sha256"] == report["key"]["canonical_sha256"],
                "reconcile_base_digest_not_bound_to_producer")
        holds = member(archive, "holds.md", 1 << 20).decode("utf-8")
        identity = observation_id(archive)
        slice_id = f"{run}{attempt:06d}"
        git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
        seen = git("log", "--first-parent", "-1", "--format=%H", f"--grep=^Catalogue-slice: {slice_id}$", "origin/main").strip()
        if seen:
            dispatch(PROMOTE, "main", {})
            return
        prior = current_catalogue_source()
        if prior:
            prior_observed = dt.datetime.fromisoformat(git("show", "-s", "--format=%aI", prior).strip())
            observed = dt.datetime.fromisoformat(report["observation"]["observed_at"])
            if observed < prior_observed:
                print("A newer catalogue observation has landed; not overwriting it with an older slice.", flush=True)
                return
            controller = git("rev-parse", "origin/main").strip()
            wait_for_prior_publication(prior, controller)
        for _ in range(2):
            git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
            base = git("rev-parse", "origin/main").strip()
            # Do not recompose past a catalogue source whose freshness and
            # publication ACK were not checked above.
            require(current_catalogue_source() == prior, "canonical_catalogue_source_changed")
            require(subprocess.run(["git", "merge-base", "--is-ancestor", producer_sha, base]).returncode == 0,
                    "reconcile_source_not_in_main_history")
            git("checkout", "--force", "--detach", base)
            command("python", "scripts/materialize-canonical-registry.py", timeout=300)
            now = dt.datetime.now(dt.timezone.utc)
            identity, candidate, patch = compose(archive, Path(REGISTRY).read_bytes(), now)
            counts = promotion_counts(report, patch)
            if candidate is None:
                # compose() already binds the immutable diff size to this
                # report. A nonempty original diff that now applies no rows
                # is not landing proof, even in a brand-new process.
                require(report["promotion_rows"] == 0, "canonical_landing_unproven_after_recompose")
                report_landed(counts)
                continue_reconcile(report, run)
                return
            Path(".datapan").mkdir(exist_ok=True)
            atomic_output.atomic_write(Path(".datapan/catalogue-release-baseline.json"), Path(REGISTRY).read_bytes())
            atomic_output.atomic_write(Path(REGISTRY), candidate)
            hf_revision = upload_candidate_to_hf(Path(REGISTRY))
            head, manifest = prepare_release(
                base, report["observation"]["observed_at"], identity, output,
                slice_id=slice_id, preparation_revision=hf_revision,
            )
            records = [item for item in json.loads(manifest)["artifacts"] if item["path"] == REGISTRY]
            require(len(records) == 1 and records[0]["sha256"] == digest(candidate) and records[0]["bytes"] == len(candidate),
                    "regenerated_manifest_does_not_bind_candidate")
            pointer = _materializer().parse_lfs_pointer(git("show", f"{head}:{REGISTRY}", binary=True))
            require(pointer == (digest(candidate), len(candidate)), "candidate_pointer_mismatch")
            branch = BRANCH_PREFIX + head
            git("push", "origin", f"{head}:refs/heads/{branch}", timeout=300)
            pr = audit_pr(branch, holds, identity, head, counts)
            exact_release_check(branch, head)
            for row in patch.values():
                check_fresh(row["verified_at"], dt.datetime.now(dt.timezone.utc))
            state = api(f"pulls/{pr}")
            require(state["state"] == "open" and state["head"]["sha"] == head and state["base"]["ref"] == "main",
                    "promotion_pr_changed_before_landing")
            if land(base, head):
                report_landed(counts)
                # Only the serialized recovery lane starts publication or
                # resumes a landed checkpoint; exact runs never race it.
                dispatch(PROMOTE, "main", {})
                return
            # False proves this candidate did not land; an uncertain result
            # raises instead, leaving the audit PR intact and preventing retry.
            api(f"pulls/{pr}", "-X", "PATCH", "-f", "state=closed")
    raise GateError("canonical_base_moved_twice")


def alert(reason):
    title = "Automated data.go.kr canonical promotion needs attention"
    url = f"https://github.com/{REPOSITORY}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    body = f"Gate: `{reason}`\n\nRun: {url}"
    page = api("issues", "-X", "GET", "-f", "state=open", "-F", "per_page=100")
    matches = [item for item in page if item["title"] == title and "pull_request" not in item]
    if matches:
        api(f"issues/{matches[0]['number']}", "-X", "PATCH", "-f", f"body={body}")
    else:
        api("issues", "-X", "POST", "-f", f"title={title}", "-f", f"body={body}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=int)
    parser.add_argument("--attempt", type=int)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dry-archive", type=Path, help="local archive assembled by the manual dry-reconcile workflow")
    parser.add_argument("--dry-replay", action="store_true", help="replay an exact prior branch dry-run artifact")
    args = parser.parse_args()
    if args.dry_archive or args.dry_replay:
        require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and os.environ.get("GITHUB_REPOSITORY") == REPOSITORY,
                "dry_preparation_requires_manual_same_repo_dispatch")
        if args.dry_archive:
            archive = zipfile.ZipFile(args.dry_archive)
        else:
            archive, _ = read_shadow(args.run, args.attempt, dry_branch=os.environ["GITHUB_REF_NAME"])
        with archive:
            dry_prepare(archive, args.output)
        return 0
    require(os.environ.get("GITHUB_REPOSITORY") == REPOSITORY and os.environ.get("GITHUB_REF") == "refs/heads/main",
            "promotion_requires_trusted_main")
    args.output.mkdir(parents=True, exist_ok=True)
    try:
        if args.run is not None:
            promote(args.run, args.attempt, args.output)
        else:
            publish_pending()
            recover_landed()
    except (GateError, OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        reason = str(exc) if isinstance(exc, GateError) else type(exc).__name__
        print(f"Promotion blocked: {reason}", flush=True)
        alert(reason)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
