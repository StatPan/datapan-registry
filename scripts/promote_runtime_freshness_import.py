"""Land one successful sanitized producer run after exact candidate verification."""

import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

SCRIPTS = str(Path(__file__).resolve().parent)
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from catalogue_verified_promotion import (  # noqa: E402
    GateError, REPOSITORY, SHA, api, command, digest, exact_release_check,
    exact_run, git, land, member, remote_tip, require,
)
from runtime_freshness_import_proof import path_for, validate  # noqa: E402


PRODUCER = "runtime-freshness-verify.yml"
BRANCH_PREFIX = "automation/runtime-freshness-verified/"
MEMBERS = {"verification.json": 32 * 1024 * 1024, "run-receipt.json": 1024 * 1024}
# Allow time for release convergence and post-admission checks. Three attempts
# at 20 minutes apply + 50 minutes exact verification leave 10 in the 220-minute job.
APPLY_TIMEOUT_SECONDS = 20 * 60


def download(run_id, expected_attempt, directory):
    initial = api(f"actions/runs/{run_id}")
    event = initial.get("event")
    require(event in {"schedule", "workflow_dispatch"}, "invalid_freshness_producer_event")
    producer = exact_run(run_id, PRODUCER, branch="main", event=event)
    revision, attempt = producer.get("head_sha", ""), producer.get("run_attempt")
    require(SHA.fullmatch(revision) and type(attempt) is int and attempt > 0
            and (expected_attempt is None or expected_attempt == attempt)
            and producer.get("status") == "completed" and producer.get("conclusion") == "success",
            "freshness_producer_not_successful")
    records = api(f"actions/runs/{run_id}/artifacts?per_page=100")
    require(records["total_count"] < 100, "ambiguous_freshness_artifacts")
    matches = [item for item in records["artifacts"]
               if item["name"] == f"runtime-freshness-{run_id}-consolidated" and not item["expired"]]
    require(len(matches) == 1, "freshness_artifact_missing_or_ambiguous")
    record = matches[0]
    # The run ID survives reruns. Do not relabel an older attempt's ZIP as
    # current merely because GitHub still lists it under that run ID.
    started = producer.get("run_started_at")
    require(isinstance(started, str) and record.get("created_at", "") >= started,
            "freshness_artifact_predates_producer_attempt")
    require(0 < record["size_in_bytes"] <= sum(MEMBERS.values()), "freshness_artifact_size_invalid")
    blob = command("gh", "api", f"repos/{REPOSITORY}/actions/artifacts/{record['id']}/zip", binary=True)
    artifact_sha256 = digest(blob)
    require(len(blob) == record["size_in_bytes"] and record.get("digest") == f"sha256:{artifact_sha256}",
            "freshness_artifact_digest_mismatch")
    after = exact_run(run_id, PRODUCER, branch="main", event=event, sha=revision)
    require(after.get("run_attempt") == attempt and after.get("conclusion") == "success",
            "freshness_producer_attempt_changed")
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        require(sorted(archive.namelist()) == sorted(MEMBERS), "unexpected_freshness_artifact_members")
        for name, limit in MEMBERS.items():
            (directory / name).write_bytes(member(archive, name, limit))
    require(json.loads((directory / "run-receipt.json").read_bytes()).get("run_id") == str(run_id),
            "freshness_receipt_run_id_mismatch")
    # Only the checked GitHub API supplies producer/attempt/artifact metadata.
    # Keep the ZIP intact; the transaction independently binds both members.
    pin = {key: producer[key] for key in ("id", "run_number", "head_sha", "run_attempt", "event")}
    require(pin["id"] == run_id, "freshness_producer_id_mismatch")
    (directory / "producer.json").write_text(json.dumps(pin), encoding="utf-8")
    (directory / "meta").write_bytes(f"{record['id']}\t{record['digest']}\n".encode("ascii"))
    (directory / "receipt.zip").write_bytes(blob)
    return revision, attempt, artifact_sha256


def prepare(base, run_id, revision, attempt, artifact_sha256, directory, cli):
    git("merge-base", "--is-ancestor", revision, base)
    git("checkout", "--detach", base)
    # Run artifact checks at every fixed-point iteration, but run the slow
    # completeness unittests only once, in the exact candidate verify workflow.
    subprocess.run([
        sys.executable, "-I", "-B", "scripts/apply-runtime-freshness-import.py",
        "--report", str(directory / "verification.json"),
        "--run-receipt", str(directory / "run-receipt.json"),
        "--datapan-command", str(cli), "--producer-repository", REPOSITORY,
        "--producer-revision", revision,
        "--producer-run-url", f"https://github.com/{REPOSITORY}/actions/runs/{run_id}",
        "--fast-forward-artifact-sha256", artifact_sha256,
        "--fast-forward-run-attempt", str(attempt),
        "--producer-bundle", str(directory),
    ], check=True, timeout=APPLY_TIMEOUT_SECONDS, env={**os.environ, "REGISTRY_TEST_SKIP_COMPLETENESS_REGRESSION": "1"})
    if not git("status", "--porcelain").strip():
        return None  # Existing byte-identical admission, as checked by the transaction.
    git("add", "--", "README.md", "docs", "fixtures", "manifest.json", "reports", "schemas")
    git("commit", "-m", f"chore: import runtime freshness run {run_id}")
    require(not git("status", "--porcelain").strip(), "unexpected_freshness_candidate_changes")
    head = git("rev-parse", "HEAD").strip()
    proof = git("show", f"{head}:{path_for(str(run_id)).as_posix()}", binary=True)
    admission = git("show", f"{head}:reports/runtime-freshness-import-admissions/{run_id}.json", binary=True)
    receipt = git("show", f"{head}:reports/runtime-freshness-imports/{run_id}.json", binary=True)
    require(git("show", "-s", "--format=%P", head).split() == [base], "freshness_candidate_base_mismatch")
    validate(proof, admission, receipt, expected_base=base)
    proof_record = json.loads(proof)
    require(proof_record["run_attempt"] == attempt and proof_record["artifact_sha256"] == artifact_sha256,
            "freshness_candidate_producer_mismatch")
    return head


def promote(run_id, revision, attempt, artifact_sha256, directory, cli):
    for _ in range(3):
        git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
        base = git("rev-parse", "origin/main").strip()
        head = prepare(base, run_id, revision, attempt, artifact_sha256, directory, cli)
        if head is None:
            print(f"Run {run_id} already admitted on {base}")
            return
        branch = BRANCH_PREFIX + head
        git("push", "origin", f"{head}:refs/heads/{branch}")
        try:
            exact_release_check(branch, head)
            if remote_tip() == base and land(base, head):
                print(f"Landed runtime freshness run {run_id} at {head}")
                return
            print("Main advanced; rebuilding and re-verifying from current main", flush=True)
        finally:
            # The unique, content-addressed verification ref is not an import PR.
            try:
                git("push", "origin", "--delete", branch)
            except subprocess.CalledProcessError:
                print(f"Could not delete temporary verification branch {branch}", file=sys.stderr)
    raise GateError("main_kept_moving_during_freshness_import")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--run-attempt", type=int)
    parser.add_argument("--datapan", type=Path, required=True)
    args = parser.parse_args()
    try:
        require(args.run_id > 0 and (args.run_attempt is None or args.run_attempt > 0), "invalid_freshness_run_identity")
        with tempfile.TemporaryDirectory(prefix="datapan-freshness-promotion-") as directory:
            root = Path(directory)
            revision, attempt, artifact_sha256 = download(args.run_id, args.run_attempt, root)
            promote(args.run_id, revision, attempt, artifact_sha256, root, args.datapan.resolve())
    except (GateError, OSError, ValueError, KeyError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print(f"FAIL runtime freshness promotion: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
