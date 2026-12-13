#!/usr/bin/env python3
"""Preflight one exact Registry release pair from read-only local staging.

Independently authenticate the producer workflow runs and exported bytes before
creating the two pin JSON files. In particular, authenticate Data's five file
hashes against the successful private Actions archive, not the staged copy;
for Health use the aggregate hash logged by its successful producer run. This
command cannot authenticate GitHub metadata or the caller's clock. Do not use
rehearsal/fixture runs, pins derived from the supplied exports, or mutable trees.

Each pin has repository, workflow (repo-relative path), ref, event, conclusion,
revision (full commit), run_id (decimal string), attempt (integer), artifact
(the Actions artifact name), and sha256 (object keyed by original export paths).
Data pins catalog-admission.json, receipts/catalog-observation.json,
candidate.json, full-diff.json and workflow-provenance.json. Health pins
runs/health-run-gha-<run_id>-1.json;
that aggregate binds all eight original shard files. Use separate staging trees
and keep both pins outside those trees. A pass is not release authorization.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import re
import sys
from contextlib import chdir
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
# Isolated Python does not automatically add the script directory.
sys.path.insert(0, str(SCRIPT_DIR))

import release_admission_receipts as admission


def load_health_builder():
    spec = importlib.util.spec_from_file_location("build_health_live_admission", SCRIPT_DIR / "build-health-live-admission.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


health = load_health_builder()

CANDIDATE_REVISION = "dce8f2c73008fea5500e9604a2a6b39db13aa659"
# SHA-256 of the raw committed files at CANDIDATE_REVISION. The pinned manifest
# in turn binds the materialized LFS source, execution plan and all release files.
CANDIDATE_SHA256 = {
    health.MANIFEST: "2ab77a4da187d99d913bbe27b82766a032f58da2c0671df218f0a8ba13f370bd",
    health.POLICY: "58ae8690e5c3a4f6a444dc98d822663eeffab300c1c9f6975c91b8d5451f935a",
    health.SELECTION: "a072096f8cd68e354e18bf410a3042f50b8f3282446e2fabf5cbcb3efe93957a",
}
DATA_REPOSITORY = "StatPan/datapan-data"
DATA_WORKFLOW = ".github/workflows/data-go-kr-catalog-full-observation.yml"
HEALTH_WORKFLOW = ".github/workflows/registry-observation-producer.yml"
DATA_ENVELOPE = "catalog-admission.json"
DATA_RECEIPT = "receipts/catalog-observation.json"
DATA_CANDIDATE = "candidate.json"
DATA_DIFF = "full-diff.json"
DATA_PROVENANCE = "workflow-provenance.json"
DATA_PATHS = {DATA_ENVELOPE, DATA_RECEIPT, DATA_CANDIDATE, DATA_DIFF, DATA_PROVENANCE}
PIN_FIELDS = {"repository", "workflow", "ref", "event", "conclusion", "revision", "run_id", "attempt", "artifact", "sha256"}


class PreflightError(ValueError):
    """A stage failure safe to report without printing evidence contents."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise PreflightError(message)


def pin_identity(pin: dict, *, repository: str, workflow: str, label: str) -> tuple[str, str]:
    require(pin.keys() == PIN_FIELDS and pin["repository"] == repository and pin["workflow"] == workflow
            and pin["ref"] == "refs/heads/main" and pin["event"] == "workflow_dispatch"
            and pin["conclusion"] == "success" and type(pin["attempt"]) is int and pin["attempt"] == 1,
            f"{label} pin is not for the dedicated successful first-attempt main workflow")
    revision, run_id = pin["revision"], pin["run_id"]
    require(isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}", revision) is not None
            and isinstance(run_id, str) and re.fullmatch(r"[1-9][0-9]{1,57}", run_id) is not None,
            f"{label} pin has an invalid revision or run ID")
    return revision, run_id


def pin_digests(pin: dict, paths: set[str], artifact: str, label: str) -> dict:
    digests = pin["sha256"]
    require(pin["artifact"] == artifact and isinstance(digests, dict) and digests.keys() == paths
            and all(admission.is_sha256(value) for value in digests.values()),
            f"{label} pin has the wrong artifact name, paths or SHA-256 values")
    return digests


def read_pin(path: Path, roots: tuple[Path, ...], label: str) -> dict:
    path = path.absolute()
    try:
        resolved = path.resolve(strict=True)
        require(resolved == path and not any(path.is_relative_to(root) for root in roots),
                f"{label} pin must be an independent file outside the staging roots")
        return admission.parse_json(health.read_bytes(path.parent, path.name, 8192), f"{label} pin")
    except PreflightError:
        raise
    except (ValueError, OSError, RuntimeError):
        raise PreflightError(f"{label} pin must be a readable, unambiguous JSON object") from None


def check_candidate(root: Path) -> None:
    try:
        for path, expected in CANDIDATE_SHA256.items():
            require(health.digest(health.read_bytes(root, path)) == expected,
                    f"candidate {path} bytes do not match the fixed revision")
        manifest = admission.parse_json(health.read_bytes(root, health.MANIFEST), "pinned manifest")
        # Strict admission checks bytes; require the original entry paths too,
        # rather than allowing an in-tree symlink to substitute another file.
        for entry in manifest["artifacts"]:
            with health.regular_file(root, entry["path"]) as (_, info):
                require(info.st_size == entry["bytes"], "candidate manifest artifact size does not match")
    except PreflightError:
        raise
    except (ValueError, OSError, KeyError, TypeError):
        raise PreflightError("fixed candidate files are missing, malformed or aliased") from None


def read_data(root: Path, pin: dict, digests: dict, admitted_at) -> dict:
    try:
        for relative in (DATA_CANDIDATE, DATA_DIFF):
            with health.regular_file(root, relative) as (handle, _):
                require(hashlib.file_digest(handle, "sha256").hexdigest() == digests[relative],
                        f"Data {relative} bytes do not match the independent pin")
        objects = {}
        for relative in (DATA_PROVENANCE, DATA_RECEIPT, DATA_ENVELOPE):
            raw = health.read_bytes(root, relative)
            require(health.digest(raw) == digests[relative], f"Data {relative} bytes do not match the independent pin")
            objects[relative] = admission.parse_json(raw, f"Data {relative}")
        provenance = objects[DATA_PROVENANCE]
        require(type(provenance.get("run_id")) is int and type(provenance.get("run_attempt")) is int
                and provenance == {
                    "schema_version": "datapan.catalog-workflow-provenance.v1",
                    "repository": pin["repository"], "workflow": pin["workflow"], "ref": pin["ref"],
                    "revision": pin["revision"], "run_id": int(pin["run_id"]), "run_attempt": pin["attempt"],
                    "artifact_name": pin["artifact"],
                }, "Data workflow provenance does not bind the independently pinned run")
        catalog = objects[DATA_ENVELOPE]
        require(catalog.get("receipt_kind") == admission.CATALOG_KIND and catalog.get("producer") == {
            "repository": DATA_REPOSITORY, "revision": pin["revision"], "receipt_path": DATA_RECEIPT,
            "receipt_sha256": digests[DATA_RECEIPT],
        }, "Data envelope does not bind the pinned producer and original receipt path")
        # The native validator uses Python datetime precision. Compare the
        # original Data observation against the same clock without truncation.
        observation = objects[DATA_RECEIPT].get("observation_time")
        observed = health.exact_time(observation, "Data observation")
        require(0 <= admitted_at - observed <= admission.DATA_MAX_AGE_SECONDS,
                "Data observation is stale or in the future")
        # Data emits the original observation normalized to whole UTC seconds.
        # Compare spelling as well as the instant: native datetime parsing
        # alone may truncate a future sub-microsecond fraction to zero.
        generated_at = admission.parse_time(observation, "Data observation").isoformat(timespec="seconds")
        require(catalog.get("generated_at") == generated_at.removesuffix("+00:00") + "Z",
                "Data envelope generated_at is not the canonical UTC observation second")
        return catalog
    except PreflightError:
        raise
    except (ValueError, OSError, OverflowError, RecursionError):
        raise PreflightError("Data evidence is unreadable, malformed or aliased") from None


def preflight(*, candidate_root: Path, data_root: Path, health_root: Path, data_pin: Path,
              health_pin: Path, admission_time: str) -> None:
    try:
        precise_clock = health.exact_time(admission_time, "admission time")
        clock = admission.parse_time(admission_time, "admission time")
    except (ValueError, OverflowError):
        raise PreflightError("admission time must be explicit RFC3339") from None

    roots = tuple(root.absolute() for root in (candidate_root, data_root, health_root))
    try:
        require(all(root.resolve(strict=True) == root and root.is_dir() for root in roots),
                "staging roots must be real local directories, not aliases")
    except (OSError, RuntimeError):
        raise PreflightError("staging roots must be readable local directories") from None
    require(all(not left.is_relative_to(right) for i, left in enumerate(roots)
                for j, right in enumerate(roots) if i != j), "staging roots must be distinct and disjoint")
    candidate_root, data_root, health_root = roots

    data = read_pin(data_pin, roots, "Data")
    live = read_pin(health_pin, roots, "Health")
    _, data_run = pin_identity(data, repository=DATA_REPOSITORY, workflow=DATA_WORKFLOW, label="Data")
    health_revision, health_run = pin_identity(live, repository=health.REPOSITORY, workflow=HEALTH_WORKFLOW, label="Health")
    require(data_run != health_run, "Data and Health must use distinct workflow runs")
    health_run_id = f"health-run-gha-{health_run}-1"
    aggregate = f"runs/{health_run_id}.json"
    data_hashes = pin_digests(data, DATA_PATHS, f"data-go-kr-redacted-full-observation-{data_run}", "Data")
    health_hashes = pin_digests(live, {aggregate}, f"health-registry-observation-{health_revision}-{health_run}-1", "Health")

    check_candidate(candidate_root)
    catalog = read_data(data_root, data, data_hashes, precise_clock)
    # The Data producer records these literal relative paths. Build the Health
    # envelope with the same paths and do not rewrite either producer export.
    with chdir(candidate_root):
        try:
            envelope = health.build_envelope(candidate_root=Path("."), health_root=health_root,
                                             candidate_revision=CANDIDATE_REVISION, producer_revision=health_revision,
                                             run_id=health_run_id, aggregate_sha256=health_hashes[aggregate],
                                             admission_time=admission_time)
        except (ValueError, OSError, KeyError, TypeError, OverflowError, RecursionError, re.error):
            raise PreflightError("Health producer binding, freshness or shard validation failed") from None
        try:
            admission.validate_required_pre_publication(
                [catalog, envelope], schema=admission.load_json(health.ROOT / health.SCHEMA),
                policy_path=Path(health.POLICY), manifest_path=Path(health.MANIFEST),
                artifact_roots={DATA_REPOSITORY: data_root, health.REPOSITORY: health_root}, admitted_at=clock,
                candidate_path=DATA_CANDIDATE, full_diff_path=DATA_DIFF,
            )
        except (ValueError, OSError, KeyError, TypeError, OverflowError, RecursionError, re.error):
            raise PreflightError("native strict pre-publication validation rejected the pair") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("--candidate-root", required=True, type=Path)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--health-root", required=True, type=Path)
    parser.add_argument("--data-pin", required=True, type=Path)
    parser.add_argument("--health-pin", required=True, type=Path)
    parser.add_argument("--admission-time", required=True, help="independently controlled RFC3339 admission clock")
    try:
        preflight(**vars(parser.parse_args()))
    except PreflightError as exc:
        print(f"FAIL release pair preflight: {exc}", file=sys.stderr)
        return 1
    except (ValueError, OSError, RuntimeError):
        print("FAIL release pair preflight: staged inputs are unavailable or malformed", file=sys.stderr)
        return 1
    print("OK offline release pair preflight; not publication authorization or live execution")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
