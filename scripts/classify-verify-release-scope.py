#!/usr/bin/env python3
"""Fail-closed 3-tier scope classifier for .github/workflows/verify-release.yml.

Tiers:
- `docs`: PR modifying only standalone Markdown docs (`*.md`). Heavy LFS, Go CLI,
  and proof steps are skipped while required job checks still report SUCCESS.
- `fast`: PR modifying only explicit allowlisted standalone scripts/tests/workflows
  (plus docs). Runs `make verify-fast`, diagnostic checks, py_compile, and
  auto-mapped affected unit tests (`selected_tests`).
- `full`: Non-PR events (push to main, tags, schedule, workflow_dispatch),
  `force_full` (`ci:full` label), empty changed-file sets (fail-closed), or any
  path outside the explicit `docs` + `fast` allowlists (including canonical
  `docs/*.json` artifacts, `manifest.json`, `data/**`, `reports/**`, `schemas/**`,
  and `.github/workflows/verify-release.yml`).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import pathlib
import sys
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

# Standalone Markdown documentation (explicitly excludes canonical docs/*.json).
DOCS_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "README.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "TRADEMARKS.md",
        "RELEASE_NOTES.md",
        "AGENTS.md",
    }
)

DOCS_GLOBS: tuple[str, ...] = (
    "docs/*.md",
    "docs/**/*.md",
)

# Explicit fail-closed allowlist for PR fast-lane runs.
# Any file NOT matching docs or this allowlist triggers full release verification.
FAST_LANE_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "scripts/classify-verify-release-scope.py",
        "scripts/catalogue_verified_promotion.py",
        "scripts/reconcile-coverage-evidence-percent.py",
        "scripts/collect-data-go-kr-source-rights.py",
        "scripts/collect-koreaconnect-catalog.py",
        "scripts/build-public-catalog-index.py",
        "scripts/generate-source-rights-catalog.py",
        "scripts/run-parallel-unittest.py",
        "scripts/verify-health-canary-specs.py",
        "tests/test_classify_verify_release_scope.py",
        "tests/test_catalogue_verified_promotion.py",
        "tests/test_reconcile_coverage_evidence_percent.py",
        "tests/test_koreaconnect_catalog.py",
        "tests/test_run_parallel_unittest.py",
        "tests/test_source_rights_catalog.py",
        "tests/test_source_rights_refresh.py",
        "tests/test_verify_health_canary_specs.py",
        ".github/workflows/catalogue-verified-promotion.yml",
        ".github/workflows/health-canary-spec-gate.yml",
        ".github/workflows/source-rights-refresh.yml",
    }
)


def _normalize(path: str) -> str:
    normalized = path.strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def is_docs_path(path: str) -> bool:
    normalized = _normalize(path)
    if not normalized:
        return False
    if normalized in DOCS_EXACT_PATHS:
        return True
    return any(fnmatch.fnmatch(normalized, pattern) for pattern in DOCS_GLOBS)


def is_fast_lane_path(path: str) -> bool:
    normalized = _normalize(path)
    if not normalized:
        return False
    return is_docs_path(normalized) or normalized in FAST_LANE_EXACT_PATHS


def map_selected_tests(changed_files: list[str], *, repo_root: pathlib.Path = REPO_ROOT) -> list[str]:
    selected: set[str] = set()
    for path in changed_files:
        pure = pathlib.PurePosixPath(path)
        if pure.parts and pure.parts[0] == "tests" and pure.name.startswith("test_") and pure.suffix == ".py":
            selected.add(path)
        elif len(pure.parts) == 2 and pure.parts[0] == "scripts" and pure.suffix == ".py":
            candidate = f"tests/test_{pure.stem.replace('-', '_')}.py"
            if (repo_root / candidate).is_file():
                selected.add(candidate)
        if path in {
            "scripts/classify-verify-release-scope.py",
            "tests/test_classify_verify_release_scope.py",
        }:
            selected.add("tests/test_classify_verify_release_scope.py")
    return sorted(selected)


def classify_scope(
    *,
    event_name: str,
    changed_files: list[str],
    force_full: bool = False,
    repo_root: pathlib.Path = REPO_ROOT,
) -> dict[str, Any]:
    cleaned = sorted({_normalize(raw) for raw in changed_files if _normalize(raw)})
    changed_py = [p for p in cleaned if p.endswith(".py")]
    changed_tests = [
        p
        for p in cleaned
        if p.startswith("tests/") and pathlib.PurePosixPath(p).name.startswith("test_") and p.endswith(".py")
    ]
    selected_tests = map_selected_tests(cleaned, repo_root=repo_root)

    if force_full:
        return {
            "mode": "full",
            "reason": "force_full_requested",
            "changed_count": len(cleaned),
            "full_trigger_files": cleaned,
            "changed_py": changed_py,
            "changed_tests": changed_tests,
            "selected_tests": selected_tests,
        }

    if event_name != "pull_request":
        return {
            "mode": "full",
            "reason": f"non_pr_event:{event_name}",
            "changed_count": len(cleaned),
            "full_trigger_files": [],
            "changed_py": changed_py,
            "changed_tests": changed_tests,
            "selected_tests": selected_tests,
        }

    if not cleaned:
        return {
            "mode": "full",
            "reason": "empty_changed_files_fail_closed",
            "changed_count": 0,
            "full_trigger_files": [],
            "changed_py": [],
            "changed_tests": [],
            "selected_tests": [],
        }

    if all(is_docs_path(p) for p in cleaned):
        return {
            "mode": "docs",
            "reason": "docs_only_markdown_changes",
            "changed_count": len(cleaned),
            "full_trigger_files": [],
            "changed_py": changed_py,
            "changed_tests": changed_tests,
            "selected_tests": selected_tests,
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
            "selected_tests": selected_tests,
        }

    return {
        "mode": "fast",
        "reason": "all_changed_files_in_fast_lane_allowlist",
        "changed_count": len(cleaned),
        "full_trigger_files": [],
        "changed_py": changed_py,
        "changed_tests": changed_tests,
        "selected_tests": selected_tests,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Classify verify-release.yml run scope as docs, fast, or full (fail-closed)."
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
            fh.write(f"selected_tests={' '.join(result['selected_tests'])}\n")

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
