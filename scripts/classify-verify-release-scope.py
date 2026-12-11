#!/usr/bin/env python3
"""Fail-closed scope classifier for .github/workflows/verify-release.yml.

Determines whether a workflow run may execute the bounded PR fast lane (~1-2m)
or must run full release verification (~40m+). Both lanes are downstream of
the mandatory, unclassified `make verify-fast` drift gate:

- Non-PR events (push to main, tags, schedule, workflow_dispatch) ALWAYS run full.
- Empty changed-file sets or force_full (e.g. PR label `ci:full`) ALWAYS run full.
- Any changed file outside the explicit standalone fast-lane allowlist forces full.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import pathlib
import sys
from typing import Any

# Explicit fail-closed allowlist for PR fast-lane runs.
# Any file NOT matching one of these patterns triggers full release verification.
FAST_LANE_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "CONTRIBUTING.md",
        "SECURITY.md",
        "TRADEMARKS.md",
        "RELEASE_NOTES.md",
        "AGENTS.md",
        "scripts/classify-verify-release-scope.py",
        "scripts/collect-data-go-kr-source-rights.py",
        "scripts/collect-koreaconnect-catalog.py",
        "scripts/build-public-catalog-index.py",
        "scripts/generate-source-rights-catalog.py",
        "scripts/run-parallel-unittest.py",
        "scripts/verify-health-canary-specs.py",
        "tests/test_classify_verify_release_scope.py",
        "tests/test_koreaconnect_catalog.py",
        "tests/test_run_parallel_unittest.py",
        "tests/test_source_rights_catalog.py",
        "tests/test_source_rights_refresh.py",
        "tests/test_verify_health_canary_specs.py",
        ".github/workflows/health-canary-spec-gate.yml",
        ".github/workflows/source-rights-refresh.yml",
    }
)

FAST_LANE_GLOBS: tuple[str, ...] = (
    "docs/*",
    "docs/**",
)


def is_fast_lane_path(path: str) -> bool:
    normalized = path.strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized:
        return False
    if normalized in FAST_LANE_EXACT_PATHS:
        return True
    return any(fnmatch.fnmatch(normalized, pattern) for pattern in FAST_LANE_GLOBS)


def classify_scope(
    *,
    event_name: str,
    changed_files: list[str],
    force_full: bool = False,
) -> dict[str, Any]:
    cleaned_set: set[str] = set()
    for raw_path in changed_files:
        norm = raw_path.strip()
        while norm.startswith("./"):
            norm = norm[2:]
        if norm:
            cleaned_set.add(norm)
    cleaned = sorted(cleaned_set)
    changed_py = [p for p in cleaned if p.endswith(".py")]
    changed_tests = [
        p
        for p in cleaned
        if p.startswith("tests/") and pathlib.PurePosixPath(p).name.startswith("test_") and p.endswith(".py")
    ]

    if force_full:
        return {
            "mode": "full",
            "reason": "force_full_requested",
            "changed_count": len(cleaned),
            "full_trigger_files": cleaned,
            "changed_py": changed_py,
            "changed_tests": changed_tests,
        }

    if event_name != "pull_request":
        return {
            "mode": "full",
            "reason": f"non_pr_event:{event_name}",
            "changed_count": len(cleaned),
            "full_trigger_files": [],
            "changed_py": changed_py,
            "changed_tests": changed_tests,
        }

    if not cleaned:
        return {
            "mode": "full",
            "reason": "empty_changed_files_fail_closed",
            "changed_count": 0,
            "full_trigger_files": [],
            "changed_py": [],
            "changed_tests": [],
        }

    full_triggers = [p for p in cleaned if not is_fast_lane_path(p)]
    if full_triggers:
        return {
            "mode": "full",
            "reason": "canonical_or_non_allowlisted_files_changed",
            "changed_count": len(cleaned),
            "full_trigger_files": full_triggers,
            "changed_py": changed_py,
            "changed_tests": changed_tests,
        }

    return {
        "mode": "fast",
        "reason": "all_changed_files_in_fast_lane_allowlist",
        "changed_count": len(cleaned),
        "full_trigger_files": [],
        "changed_py": changed_py,
        "changed_tests": changed_tests,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Classify verify-release.yml run scope as fast or full (fail-closed)."
    )
    parser.add_argument("--event-name", required=True)
    parser.add_argument("--changed-files-file", type=pathlib.Path, default=None)
    parser.add_argument("--changed-file", action="append", default=[])
    parser.add_argument("--force-full", action="store_true")
    parser.add_argument("--github-output", type=pathlib.Path, default=None)
    args = parser.parse_args(argv)

    files = list(args.changed_file)
    if args.changed_files_file is not None and args.changed_files_file.is_file():
        files.extend(
            line.strip()
            for line in args.changed_files_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )

    result = classify_scope(
        event_name=args.event_name,
        changed_files=files,
        force_full=args.force_full,
    )

    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as fh:
            fh.write(f"mode={result['mode']}\n")
            fh.write(f"reason={result['reason']}\n")
            fh.write(f"changed_count={result['changed_count']}\n")
            fh.write(f"changed_py={' '.join(result['changed_py'])}\n")
            fh.write(f"changed_tests={' '.join(result['changed_tests'])}\n")

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
