"""Rebuild a verified-only candidate, land atomically, and dispatch publication."""

from __future__ import annotations

import argparse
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
import time
import zipfile

from catalogue_shadow_input import latest_observation
from catalogue_side_effect import claim, claim_continuation, request


SHADOW = "catalogue-reconcile-shadow.yml"
VERIFY = "verify-release.yml"
PUBLISH = "huggingface-distribution.yml"
ACK = "canonical-update-publication-ack.yml"
PROMOTE = "catalogue-verified-promotion.yml"
PUBLISH_STEPS = {"Publish two-phase immutable distribution", "Verify published pointer anonymously"}
REGISTRY = "data/data-go-kr.registry.json"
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


def command(*args, binary=False, timeout=120):
    return subprocess.check_output(args, text=not binary, timeout=timeout)


def git(*args, **kwargs):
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
    require(initial.get("id") == run_id and initial.get("status") == "completed"
            and SHA.fullmatch(initial.get("head_sha", "")), "reconcile_run_identity_mismatch")
    if not dry_branch:
        marker = re.fullmatch(r"Catalogue ([1-9][0-9]*) / resume (?:0|[1-9][0-9]*)", initial["display_title"])
        require(marker and attempt == 1, "not_an_automated_reconcile_run")
    eligible = {"success", "failure"} if dry_branch else {"success"}
    require(initial.get("conclusion") in eligible and initial.get("run_attempt") == attempt,
            "reconcile_run_not_successful")
    records = api(f"actions/runs/{run_id}/artifacts?per_page=100")
    require(type(records["total_count"]) is int and records["total_count"] == len(records["artifacts"]) < 100,
            "ambiguous_reconcile_artifacts")
    matches = [item for item in records["artifacts"] if item["name"] == f"catalogue-shadow-{run_id}-{attempt}"
               and not item["expired"]]
    require(len(matches) == 1, "reconcile_artifact_missing_or_ambiguous")
    artifact = matches[0]
    origin = artifact["workflow_run"]
    require(origin["id"] == run_id and origin["head_sha"] == initial["head_sha"] and origin["head_branch"] == branch
            and origin["repository_id"] == origin["head_repository_id"] == initial["repository"]["id"]
            and type(artifact["id"]) is int and artifact["id"] > 0 and artifact["expired"] is False,
            "reconcile_artifact_origin_mismatch")
    require(0 < artifact["size_in_bytes"] <= 128 * 1024 * 1024, "reconcile_artifact_too_large")
    data = command("gh", "api", f"repos/{REPOSITORY}/actions/artifacts/{artifact['id']}/zip", binary=True)
    require(len(data) == artifact["size_in_bytes"] and artifact.get("digest") == f"sha256:{digest(data)}",
            "reconcile_artifact_digest_mismatch")
    after = exact_run(run_id, SHADOW, branch=branch, event=event, sha=initial["head_sha"])
    require(all(after[key] == initial[key] for key in ("id", "status", "run_attempt", "conclusion", "display_title")),
            "reconcile_attempt_changed")
    archive = zipfile.ZipFile(io.BytesIO(data))
    if not dry_branch:
        report = json.loads(member(archive, "evidence.json", 16 << 20))
        require(report["observation"]["producer_run_id"] == marker[1], "reconcile_collector_mismatch")
        if report["pending"]:
            validate_resume(report, json.loads(member(archive, "checkpoint.json", 16 << 20)))
    return archive, initial["head_sha"]


# Producer v9 persists only classified, non-transient holds. Unknown future
# classes require review before they can suppress a fetch on resume.
REVIEW_REASONS = frozenset("""
    link_invalid_response_headers detail_response_too_large unsupported_displayed_request_address
    link_identity_or_url_invalid link_host_not_registered link_operation_missing catalog_identity_invalid
    listed_dataset_detail_missing catalog_invalid_json catalog_invalid_dataset catalog_identity_missing
    catalog_identity_conflicting unsupported_detail_kind malformed_detail_operations no_detail_operations
    unsupported_probe_target detail_operations_not_fully_verified link_operation_contract_requires_review
    declared_operation_contract reviewed_seoul_link_identity_mismatch reviewed_seoul_owner_set_mismatch
    reviewed_seoul_list_metadata_requires_review link_operation_identity_unmatched upstream_tombstone_requires_review
    license_or_rights_change operation_kind_change existing_tombstone_requires_review list_field_clear_requires_review
    list_detail_conflict operation_identity_unmatched_or_ambiguous operation_route_invalid incomplete_detail_verification
    verified_operation_missing_list_spec operation_method_not_representable operation_parameter_contract_requires_review
    official_requiredness_scope_requires_review detail_differs_from_canonical operation_route_or_identity_change
""".split())


def known_review_reason(reason):
    if reason in REVIEW_REASONS:
        return True
    # Budget.get never returns a transport failure, transient or throttled
    # status. fetch_detail persists every other non-200 response as a hold.
    match = re.fullmatch(r"(?:catalog|detail|link_resolver)_http_([1-4][0-9]{2})", reason)
    return bool(match and int(match[1]) not in {200, 408, 425, 429})


def validate_resume(report, checkpoint):
    key = report["key"]
    require(isinstance(checkpoint, dict) and checkpoint.get("key") == key
            and type(checkpoint.get("requests")) is int and checkpoint["requests"] >= 0
            and type(report["requests_total"]) is int and checkpoint["requests"] == report["requests_total"]
            and isinstance(checkpoint.get("attempts"), dict) and isinstance(checkpoint.get("review"), dict)
            and key["policy"] == importlib.import_module("reconcile-catalogue-shadow").POLICY
            and isinstance(report["per_id"], dict) and type(report["pending"]) is int
            and report["pending"] == sum(item["disposition"] == "retry_pending" for item in report["per_id"].values()),
            "reconcile_checkpoint_mismatch")
    # Attempt history carries across observations. Counts are independent of
    # this checkpoint's request count; require bounded signed counters.
    require(all(re.fullmatch(r"[0-9]+", identity) and type(count) is int and 0 <= count < 2**31
                for identity, count in checkpoint["attempts"].items()),
            "reconcile_attempt_counter_invalid")
    for identity, reason in checkpoint["review"].items():
        # A rebase can retire an old held row. If still present it must be
        # the exact reported hold, never a pending or verified row.
        item = report["per_id"].get(identity)
        require(re.fullmatch(r"[0-9]+", identity) and isinstance(reason, str)
                and known_review_reason(reason)
                and (item is None or (item["disposition"] == "needs_review" and item.get("reason") == reason)),
                "reconcile_review_mismatch")
    # Re-admit the immutable producer's archive, not the title or a new provider
    # observation. A different attempt, artifact, list or digest invalidates it.
    proof = report["observation"]
    _, _, admitted = latest_observation(REPOSITORY, "main", proof["producer_run_id"])
    require(admitted == proof and proof["observation_id"] == key["observation_id"],
            "reconcile_observation_mismatch")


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
    if workflow == SHADOW:
        status, _ = request(f"actions/workflows/{workflow}/dispatches", {"ref": ref, "inputs": inputs})
        require(status in {200, 201, 204}, "continuation_dispatch_unconfirmed")
        return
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


def publish_pending():
    git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    controller = git("rev-parse", "origin/main").strip()
    source = current_catalogue_source()
    if not source or remote_tip(ACK_PREFIX + source):
        return False
    require(SHA.fullmatch(source) and "Catalogue-manifest" in commit_trailers(source), "pending_promotion_identity_invalid")
    marker = f"Catalogue publication {source}"
    runs = api(f"actions/workflows/{PUBLISH}/runs", "-X", "GET", "-f", "branch=main", "-F", "per_page=100")["workflow_runs"]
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
    parents = git("show", "-s", "--format=%P", head).split()
    require(parents == [base], "candidate_parent_mismatch")
    try:
        git("push", "origin", f"{head}:refs/heads/main")
    except subprocess.CalledProcessError:
        actual = remote_tip()
        if actual == head:
            return True  # response lost after atomic update
        if actual and actual != base:
            return False  # retry from the new base; never force-push
        raise GateError("canonical_fast_forward_rejected") from None
    return True


def audit_pr(branch, output, identity, sha, counts):
    require(SHA.fullmatch(sha) and branch == BRANCH_PREFIX + sha, "promotion_branch_mismatch")
    prs = api("pulls", "-X", "GET", "-f", f"head=StatPan:{branch}", "-f", "base=main", "-f", "state=all")
    require(isinstance(prs, list) and len(prs) <= 1, "promotion_pr_ambiguous")

    def checked(pr):
        require(pr["state"] == "open" and pr["head"]["sha"] == sha and pr["head"]["ref"] == branch
                and pr["head"]["repo"]["full_name"] == pr["base"]["repo"]["full_name"] == REPOSITORY
                and pr["base"]["ref"] == "main" and type(pr["number"]) is int and pr["number"] > 0,
                "promotion_pr_identity_mismatch")
        return pr["number"]

    if prs:
        return checked(prs[0])
    body = (f"Verified-only data.go.kr promotion for observation `{identity}`.\n\n"
            f"Candidate `{sha}`; exact full release CI is required before a non-force fast-forward.\n\n"
            + promotion_summary(counts, "Candidate rows") + "\n\n"
            + (output / "holds.md").read_text() + "\n🤖 Generated with [Claude Code](https://claude.com/claude-code)")
    require(claim(f"audit/{sha}", sha), "promotion_pr_creation_unconfirmed")
    status, data = request("pulls", {"head": branch, "base": "main", "body": body,
                                     "title": "Promote verified data.go.kr catalogue deltas"})
    require(status == 201, "promotion_pr_creation_unconfirmed")
    return checked(json.loads(data))


def stage_generated():
    changed = git("diff", "HEAD", "--name-only", "-z").split("\0")[:-1]
    untracked = git("ls-files", "--others", "--exclude-standard", "-z").split("\0")[:-1]
    unexpected = [path for path in changed + untracked if not (path == REGISTRY or path in {"manifest.json", "README.md", "policy/data-go-kr-operation-denominator-expectation.json", "fixtures/source-provenance/regional-baseline-v0-pin.json"}
                or path.startswith(("docs/", "reports/", "examples/", "drafts/operation-assertion-policies/", "fixtures/operation-assertion-policies/")))]
    require(not unexpected, f"unexpected_generated_file: {unexpected[:10]!r}")
    if changed or untracked:
        git("add", "-A", "--", *changed, *untracked)


def build_commit(parent, message, stamp):
    tree = git("write-tree").strip()
    args = ["git", "commit-tree", tree, "-p", parent, "-m", message]
    return subprocess.check_output(args, text=True, env={**os.environ,
        "GIT_AUTHOR_NAME": "github-actions[bot]", "GIT_COMMITTER_NAME": "github-actions[bot]",
        "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
        "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
        "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}).strip()


def prepare_release(base, stamp, identity, output, cli=None, *, slice_id=None):
    """Regenerate all evidence and commit the single verified candidate tree."""
    helper = importlib.import_module("refresh-canonical-snapshot-evidence")
    fixture = "1a3088f64c0ff00fbf31e0e28cb37e3fc3d7dc07"
    if subprocess.run(["git", "cat-file", "-e", f"{fixture}^{{commit}}"], capture_output=True).returncode:
        git("fetch", "--no-tags", "--depth=1", "origin", fixture)
    cli = Path(cli) if cli else output / "datapan-cli"
    if not cli.exists():
        cli.mkdir()
        command("git", "-C", str(cli), "init", "-q")
        pin = helper.pinned_cli_revision(Path.cwd())
        ref = "refs/catalogue/cli/" + pin
        command("git", "-C", str(cli), "fetch", "--no-tags", "--no-write-fetch-head", "--depth=1",
                "https://github.com/StatPan/datapan-cli.git", f"{pin}:{ref}", timeout=180)
        require(command("git", "-C", str(cli), "rev-parse", ref + "^{commit}").strip() == pin,
                "unexpected_cli_revision")
        command("git", "-C", str(cli), "checkout", "--detach", pin)
    from canonical_update_pr import update_registry_manifest_artifact

    registry = Path(REGISTRY)
    update_registry_manifest_artifact(Path.cwd(), registry, registry.stat().st_size, digest(registry.read_bytes()))
    helper.run_source_refresh(repository_root=Path.cwd(), datapan_cli=cli, registry=registry,
                              verification=Path("reports/latest-verification.json"),
                              previous_registry=Path(".datapan/catalogue-release-baseline.json"), stable_generated_at=stamp)
    command("python", "scripts/operation_document_evidence.py", "--reconcile", "--preserve-prior-queue", timeout=360)
    command("python", "scripts/generate-operation-assertion-policies.py")
    # Scratch regeneration copies tracked paths only; include new source evidence.
    stage_generated()
    subprocess.run(["make", "regen"], check=True, timeout=1000)
    stage_generated()
    subprocess.run(["make", "verify-fast"], check=True, timeout=360)
    manifest = Path("manifest.json").read_bytes()
    attribution = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
    # Exact workflow_dispatch validation is unaffected by the push/PR skip token.
    slice_trailer = f"Catalogue-slice: {slice_id}\n" if slice_id else ""
    message = ("data: promote verified data.go.kr catalogue deltas [skip ci]\n\n"
               f"{TRAILER}: {identity}\n{slice_trailer}Catalogue-manifest: {digest(manifest)}\n\n{attribution}")
    return build_commit(base, message, stamp), manifest


def dry_prepare(archive, output):
    base = git("rev-parse", "HEAD").strip()
    baseline = Path(REGISTRY).read_bytes()
    report = json.loads(member(archive, "evidence.json", 16 << 20))
    identity, candidate, _ = compose(archive, baseline, dt.datetime.now(dt.timezone.utc))
    for name, limit in (("evidence.json", 16 << 20), ("promotion-diff.json", 16 << 20), ("holds.md", 1 << 20)):
        (output / name).write_bytes(member(archive, name, limit))
    if candidate is None:
        return
    Path(".datapan").mkdir(exist_ok=True)
    Path(".datapan/catalogue-release-baseline.json").write_bytes(baseline)
    Path(REGISTRY).write_bytes(candidate)
    git("lfs", "install", "--local")
    head, manifest = prepare_release(base, report["observation"]["observed_at"], identity, output)
    for name, diff in (("release-diff-stat.txt", "--stat"), ("release-diff-numstat.txt", "--numstat")):
        (output / name).write_text(git("diff", diff, base, head))
    (output / "release-sha256.txt").write_text(f"{digest(manifest)}  manifest.json\n{digest(candidate)}  {REGISTRY}\n")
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


def continuation_window_open(day):
    # Leave two transport timeouts between a send and the UTC reset. A slow
    # history read or slot collision cannot spend yesterday's capacity today.
    now = dt.datetime.now(dt.timezone.utc)
    return now.date() == day == (now + dt.timedelta(minutes=1)).date()


def continue_reconcile(report, run, producer_sha):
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
    require(type(rows["total_count"]) is int and rows["total_count"] == len(rows["workflow_runs"]),
            "continuation_history_incomplete")
    continuations = [row for row in rows["workflow_runs"]
                     if re.fullmatch(r"Catalogue [1-9][0-9]* / resume [1-9][0-9]*", row["display_title"])]
    if any(row["display_title"] == marker for row in continuations):
        return
    visible = sum(dt.datetime.fromisoformat(row["created_at"]).date() == today for row in continuations)
    if visible >= 8:
        print("::warning::UTC-day continuation limit reached; pending rows remain in the checkpoint.", flush=True)
        return
    require(re.fullmatch(r"[1-9][0-9]*", str(collector)) and type(run) is int and run > 0,
            "invalid_continuation_identity")
    # A legacy checkpoint may already have dispatched before this protocol
    # existed. Its absence from Actions history cannot authorize a new POST.
    if not SHA.fullmatch(producer_sha) or not git("ls-tree", producer_sha, "--", "scripts/catalogue_side_effect.py").strip():
        print("::warning::Pre-fence checkpoint; awaiting the next observation.", flush=True)
        return
    if not continuation_window_open(today):
        print("::warning::Continuation deferred at the UTC budget boundary.", flush=True)
        return
    if not claim_continuation(collector, run, today, visible, remote_tip):
        print("::warning::Continuation already reserved or UTC budget unavailable; no retry.", flush=True)
        return
    if not continuation_window_open(today):
        # Durable positive proof of NOT sending, written only on this return
        # path. A lost workflow POST never creates an unsent marker.
        claim(f"unsent/{today}/{collector}/{run}", os.environ["GITHUB_SHA"])
        print("::warning::Continuation reservation crossed the UTC budget boundary; not dispatched.", flush=True)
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
    archive, producer_sha = read_shadow(run, attempt)
    with archive:
        report = json.loads(member(archive, "evidence.json", 16 << 20))
        require(observation_id(archive) == commit_trailers(source)[TRAILER], "landed_slice_observation_mismatch")
        continue_reconcile(report, run, producer_sha)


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
        (output / "holds.md").write_bytes(member(archive, "holds.md", 1 << 20))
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
            if not remote_tip(ACK_PREFIX + prior):
                dispatch(PROMOTE, "main", {})
                await_publication_ack(prior)
        git("lfs", "install", "--local")
        for _ in range(2):
            git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
            base = git("rev-parse", "origin/main").strip()
            require(subprocess.run(["git", "merge-base", "--is-ancestor", producer_sha, base]).returncode == 0,
                    "reconcile_source_not_in_main_history")
            git("checkout", "--force", "--detach", base)
            command("python", "scripts/materialize-canonical-registry.py", timeout=300)
            now = dt.datetime.now(dt.timezone.utc)
            identity, candidate, patch = compose(archive, Path(REGISTRY).read_bytes(), now)
            counts = promotion_counts(report, patch)
            if candidate is None:
                report_landed(counts)
                continue_reconcile(report, run, producer_sha)
                return
            Path(".datapan").mkdir(exist_ok=True)
            Path(".datapan/catalogue-release-baseline.json").write_bytes(Path(REGISTRY).read_bytes())
            Path(REGISTRY).write_bytes(candidate)
            head, manifest = prepare_release(base, report["observation"]["observed_at"], identity, output, slice_id=slice_id)
            records = [item for item in json.loads(manifest)["artifacts"] if item["path"] == REGISTRY]
            require(len(records) == 1 and records[0]["sha256"] == digest(candidate) and records[0]["bytes"] == len(candidate),
                    "regenerated_manifest_does_not_bind_candidate")
            from importlib import import_module
            pointer = import_module("materialize-canonical-registry").parse_lfs_pointer(git("show", f"{head}:{REGISTRY}", binary=True))
            require(pointer == (digest(candidate), len(candidate)), "candidate_lfs_pointer_mismatch")
            branch = BRANCH_PREFIX + head
            git("lfs", "push", "--object-id", "origin", pointer[0], timeout=600)
            git("push", "origin", f"{head}:refs/heads/{branch}", timeout=300)
            pr = audit_pr(branch, output, identity, head, counts)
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
            api(f"pulls/{pr}", "-X", "PATCH", "-f", "state=closed")
    raise GateError("canonical_base_moved_twice")


def alert(reason):
    title = "Automated data.go.kr canonical promotion needs attention"
    url = f"https://github.com/{REPOSITORY}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    body = f"Gate: `{reason}`\n\nRun: {url}"
    # Stable repository-owned incident, not a non-unique title lookup. PATCH
    # the same resource even after closure, timeout or a concurrent alert.
    issue = api("issues/1023")
    require(issue["id"] == 6981217423 and issue["number"] == 1023 and issue["title"] == title
            and issue["user"]["login"] == "StatPan" and "pull_request" not in issue,
            "catalogue_alert_identity_mismatch")
    if issue["state"] != "open" or issue["body"] != body:
        api("issues/1023", "-X", "PATCH", "-f", "state=open", "-f", f"body={body}")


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
        args.output.mkdir(parents=True, exist_ok=True)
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
