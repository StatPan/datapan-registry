#!/usr/bin/env python3
"""Check the approved Registry inputs and declared scope, not collection results."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


REPOSITORY = Path(__file__).resolve().parents[1]
APPROVED_REVISION = "dce8f2c73008fea5500e9604a2a6b39db13aa659"
MANIFEST = "manifest.json"
POLICY = "policy/release-receipt-admission.json"
SOURCE = "data/data-go-kr.registry.json"
TARGET_LIST = "reports/data-go-kr/runtime-candidates.json"
TARGET_ID = "data-go-kr-open-data-list"
TARGET_DIGEST = "e2596134b3d79a9c3364280cac2b40ed1f3849644b215e24d7ed293bb053318e"
PAGE_BOOTSTRAP = "datapan.data-go-kr-catalog-page-bootstrap.v1"
EXPECTED_DECLARATION = {
    "schema_version": "datapan.data-go-kr-catalog-pagination.v1",
    "registry_revision": APPROVED_REVISION,
    "target_list": TARGET_LIST,
    "target_list_sha256": TARGET_DIGEST,
    "target_id": TARGET_ID,
    "pagination": {"first_page": 1, "per_page": 100, "max_pages_per_pass": 400},
    "scope": {"filters": {}, "active_only": False},
    "bounds": {
        "max_requests_total": 800,
        "max_records_total": 80000,
        "max_response_bytes": 1048576,
        "max_response_bytes_total": 134217728,
        "min_request_interval_seconds": 1,
        "request_timeout_seconds": 5,
        "collection_timeout_seconds": 1200,
    },
}


class PreflightError(ValueError):
    """A failure safe to report without revealing input contents or paths."""


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def json_object(raw: bytes, label: str) -> dict:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, RecursionError):
        raise PreflightError(f"{label} must be an unambiguous UTF-8 JSON object") from None


@contextmanager
def regular_file(path: Path, label: str):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PreflightError(f"{label} must be a regular file without links")
            yield handle, info.st_size
    except OSError:
        raise PreflightError(f"{label} is not readable as a local file") from None


def read_small(path: Path, limit: int, label: str) -> bytes:
    with regular_file(path, label) as (handle, _):
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise PreflightError(f"{label} exceeds its size limit")
    return raw


def candidate_path(root: Path, relative: str, label: str) -> Path:
    path = root / relative
    try:
        if path.parent.resolve(strict=True) != path.parent:
            raise PreflightError(f"{label} must use the fixed path inside the candidate root")
    except (OSError, RuntimeError):
        raise PreflightError(f"{label} is not readable inside the candidate root") from None
    return path


def git_object(kind: str, object_name: str) -> bytes:
    # Do not inherit Git overrides, credential helpers, proxy settings or tokens.
    # Deny all Git transports as a backstop on versions without lazy-fetch control.
    env = {
        "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    }
    try:
        return subprocess.run(
            ["git", "--no-replace-objects", "cat-file", kind, object_name],
            cwd=REPOSITORY, env=env, check=True, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise PreflightError("approved Registry Git objects are unavailable locally") from None


def validate_declaration(path: Path) -> None:
    value = json_object(read_small(path, 4096, "declaration"), "declaration")
    if value.get("schema_version") == PAGE_BOOTSTRAP:
        raise PreflightError("page-bootstrap samples are not a full-diff declaration")
    # Compare serialized JSON, not Python values (where True == 1 and 1.0 == 1).
    try:
        matches = json.dumps(value, sort_keys=True, allow_nan=False) == json.dumps(
            EXPECTED_DECLARATION, sort_keys=True,
        )
    except ValueError:
        matches = False
    if not matches:
        raise PreflightError("declaration must match the approved full, unfiltered source contract exactly")


def verify_candidate(root: Path, revision: str) -> None:
    if git_object("-t", revision) != b"commit\n":
        raise PreflightError("approved Registry revision is not a local commit")

    def blob(path: str) -> bytes:
        return git_object("blob", f"{revision}:{path}")

    def verify_small(path: str, label: str) -> bytes:
        committed = blob(path)
        if read_small(candidate_path(root, path, label), len(committed), label) != committed:
            raise PreflightError(f"{label} does not match the approved committed bytes")
        return committed

    manifest = json_object(verify_small(MANIFEST, "manifest"), "committed manifest")
    verify_small(POLICY, "admission policy")
    if hashlib.sha256(blob(TARGET_LIST)).hexdigest() != TARGET_DIGEST:
        raise PreflightError("committed target list does not match the approved target binding")

    pointer = re.fullmatch(
        rb"version (?:https://huggingface\.co/datasets/StatPan/datapan-registry/spec/v1|https://git-lfs\.github\.com/spec/v1)\noid sha256:([0-9a-f]{64})\nsize ([1-9][0-9]*)\n",
        blob(SOURCE),
    )
    if pointer is None:
        raise PreflightError("approved source must have a canonical Git LFS binding")
    digest = pointer[1].decode("ascii")
    size = int(pointer[2])
    artifacts = manifest.get("artifacts")
    if manifest.get("source_registry") != SOURCE or not isinstance(artifacts, list):
        raise PreflightError("manifest does not declare the approved source path")
    entries = [a for a in artifacts if isinstance(a, dict) and a.get("path") == SOURCE]
    if (len(entries) != 1 or type(entries[0].get("bytes")) is not int
            or entries[0]["bytes"] != size or entries[0].get("sha256") != digest):
        raise PreflightError("manifest source entry does not match the committed Git LFS binding")

    label = "materialized source"
    with regular_file(candidate_path(root, SOURCE, label), label) as (handle, actual_size):
        if actual_size != size:
            raise PreflightError("materialized source size does not match the committed binding")
        if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
            raise PreflightError("materialized source digest does not match the committed binding")


def precheck(root: Path, revision: str, declaration: Path) -> None:
    if revision != APPROVED_REVISION:
        raise PreflightError("Registry revision must be the exact approved full commit SHA")
    validate_declaration(declaration)
    try:
        root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        raise PreflightError("candidate root must be available locally") from None
    verify_candidate(root, revision)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--candidate-root", required=True, type=Path)
    parser.add_argument("--registry-revision", required=True)
    parser.add_argument("--declaration", required=True, type=Path)
    args = parser.parse_args()
    try:
        precheck(args.candidate_root, args.registry_revision, args.declaration)
    except PreflightError as exc:
        print(f"FAIL catalogue full-diff preflight: {exc}", file=sys.stderr)
        return 1
    print("OK catalogue full-diff preflight: approved inputs and scope only; not evidence or admission")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
