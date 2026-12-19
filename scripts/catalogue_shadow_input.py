"""Adapt the existing collector discovery and archive admission to shadow use."""

import datetime as dt
import hashlib
import json
import pathlib
import stat
import subprocess
import tempfile
import zipfile

import upstream_catalogue_handoff as handoff

MEMBERS = {
    "candidate.registry.json", "catalog-diff.json",
    "upstream-refresh-evidence.json", "upstream-refresh-work-packet.json",
}
MAX_ARCHIVE = 256 * 1024 * 1024
sha256 = hashlib.sha256


def latest_observation(repository, branch, collector_run=None):
    now = dt.datetime.now(dt.timezone.utc)
    budget = handoff.GitHubReadBudget(handoff.gh_api_json)
    # Only ten-day observations are admissible below. Leave room for queue
    # delay and exact verification within the unchanged 40-read budget.
    workflow_id, runs = handoff._run_rows(budget, repository=repository, default_branch=branch,
                                           now=now, lookback_days=12)
    eligible = [row for row in runs if handoff._trusted_completed_summary(
        row, workflow_id=workflow_id, repository=repository, default_branch=branch,
    )]
    if collector_run:
        eligible = [row for row in eligible if str(row["id"]) == collector_run]
    eligible.sort(key=lambda row: (handoff.parse_time(row["run_started_at"]), int(row["id"])), reverse=True)
    for latest in eligible:
        name = f"upstream-catalog-refresh-{latest['id']}"
        artifacts = budget.get(f"repos/{repository}/actions/runs/{latest['id']}/artifacts")["artifacts"]
        if any(item["name"] == name and not item["expired"] for item in artifacts):
            break
    else:
        raise handoff.HandoffError("shadow_no_trusted_collector_run")
    exact = handoff._exact_observation(
        budget, latest, workflow_id=workflow_id, repository=repository, default_branch=branch, now=now,
    )
    return authenticated_archive(repository, budget, latest, exact, now)


def authenticated_archive(repository, budget, latest, exact, now):
    if now - handoff.parse_time(exact["run_started_at"]) > dt.timedelta(days=10):
        raise handoff.HandoffError("shadow_collector_observation_overdue")
    if exact["artifact_size_bytes"] > MAX_ARCHIVE:
        raise handoff.HandoffError("shadow_collector_archive_too_large")
    with tempfile.TemporaryDirectory() as root:
        archive = pathlib.Path(root) / "collector.zip"
        with archive.open("wb") as output:
            subprocess.run(["gh", "api", f"repos/{repository}/actions/artifacts/{exact['artifact_id']}/zip"],
                           stdout=output, check=True, timeout=120)
        after = budget.get(f"repos/{repository}/actions/runs/{exact['producer_run_id']}")
        if not handoff._same_run_identity(latest, after):
            raise handoff.HandoffError("shadow_collector_attempt_changed")
        return bind_archive(archive, {**exact, "repository": repository}, now)


def bind_archive(archive, exact, now):
    # Check the authenticated container before decompressing. The existing
    # admission validator binds all evidence and bytes to this exact selection.
    if (archive.stat().st_size != exact["artifact_size_bytes"]
            or sha256(archive.read_bytes()).hexdigest() != exact["artifact_digest_sha256"]):
        raise handoff.HandoffError("shadow_collector_archive_mismatch")
    with zipfile.ZipFile(archive) as bundle:
        members = [member for member in bundle.infolist() if not member.is_dir()]
        if ({member.filename for member in members} != MEMBERS or len(members) != len(MEMBERS)
                or sum(member.file_size for member in members) > MAX_ARCHIVE
                or any(stat.S_ISLNK(member.external_attr >> 16) for member in members)):
            raise handoff.HandoffError("shadow_collector_archive_members_invalid")
        snapshot = bundle.read("candidate.registry.json")
        diff = bundle.read("catalog-diff.json")
        evidence_bytes = bundle.read("upstream-refresh-evidence.json")
    evidence = json.loads(evidence_bytes)
    expected = {key: exact[key] for key in handoff.COLLECTOR_ADMISSION_AUTHENTICATED_FIELDS}
    proof = handoff.validate_collector_admission_envelope({
        **expected, "schema_version": "datapan.upstream-catalogue-admission-envelope.v1",
        "observed_at": evidence["observed_at"], "refresh_evidence_sha256": sha256(evidence_bytes).hexdigest(),
        "archive_sha256": exact["artifact_digest_sha256"], "archive_size_bytes": exact["artifact_size_bytes"],
    }, expected=expected, evidence=evidence, candidate_sha256=sha256(snapshot).hexdigest(),
        evidence_sha256=sha256(evidence_bytes).hexdigest(), diff_sha256=sha256(diff).hexdigest(),
        source_id="data_go_kr", archive_path=archive, producer_run_url=exact["producer_url"], now=now)
    if not (handoff.parse_time(proof["run_started_at"]) - dt.timedelta(minutes=5)
            <= handoff.parse_time(proof["observed_at"]) <= handoff.parse_time(proof["run_completed_at"])):
        raise handoff.HandoffError("shadow_collector_observation_time_invalid")
    proof["observation_id"] = handoff.admission_id(
        proof["producer_run_id"], proof["run_attempt"], proof["refresh_evidence_sha256"],
    )
    proof["list_sha256"] = evidence["snapshot"]["sha256"]
    return json.loads(snapshot), evidence, proof
