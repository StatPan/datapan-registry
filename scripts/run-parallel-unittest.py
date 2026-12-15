#!/usr/bin/env python3
"""Stdlib-only parallel unittest runner for slow, isolated test suites.

Partitions discovered unittest cases into up to `--workers` persistent shards
and runs each shard in an isolated `python -m unittest <test_ids...>` subprocess
so process-local caches/memos stay warm across tests in a shard. Classes that
override `setUpClass` are kept intact in a single shard so class fixtures run
once. When optional duration hints (`--durations-file`, default
`tests/parallel-unittest-durations.json`) are present, groups are packed with
longest-processing-time-first (LPT) scheduling; missing or stale hints only
affect shard balance, never which tests run. Fails closed if zero tests are
discovered, executed count mismatches, or any shard exits non-zero.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pathlib
import subprocess
import sys
import time
import unittest
from collections import defaultdict
from typing import Any


DEFAULT_DURATIONS_FILE = pathlib.Path("tests/parallel-unittest-durations.json")


def _path_to_module_name(target: str) -> str:
    cleaned = target.strip()
    if cleaned.endswith(".py"):
        rel = pathlib.PurePosixPath(cleaned.replace("\\", "/"))
        if rel.is_absolute():
            rel = pathlib.PurePosixPath(pathlib.Path(cleaned).resolve().relative_to(pathlib.Path.cwd().resolve()).as_posix())
        parts = list(rel.with_suffix("").parts)
        while parts and parts[0] == ".":
            parts.pop(0)
        return ".".join(parts)
    return cleaned


def _iter_cases(suite: unittest.TestSuite) -> list[unittest.TestCase]:
    cases: list[unittest.TestCase] = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            cases.extend(_iter_cases(item))
        else:
            cases.append(item)
    return cases


def _has_custom_setup_class(cls: type[unittest.TestCase]) -> bool:
    for base in cls.__mro__:
        if base is unittest.TestCase:
            return False
        if "setUpClass" in base.__dict__ or "tearDownClass" in base.__dict__:
            return True
    return False


def discover_test_groups(targets: list[str]) -> list[list[str]]:
    """Return atomic groups of test IDs; classes with custom setUpClass stay grouped."""
    loader = unittest.TestLoader()
    groups: list[list[str]] = []
    seen_ids: set[str] = set()

    for target in targets:
        module_name = _path_to_module_name(target)
        suite = loader.loadTestsFromName(module_name)
        by_class: dict[type[unittest.TestCase], list[str]] = defaultdict(list)
        for case in _iter_cases(suite):
            test_id = case.id()
            if test_id in seen_ids:
                continue
            seen_ids.add(test_id)
            by_class[type(case)].append(test_id)

        for cls, ids in by_class.items():
            if _has_custom_setup_class(cls):
                groups.append(sorted(ids))
            else:
                for test_id in sorted(ids):
                    groups.append([test_id])

    return groups


def load_duration_hints(path: pathlib.Path | None) -> dict[str, float]:
    """Load {test_id: seconds}; unreadable or malformed hints are ignored (balance only)."""
    if path is None or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    durations = raw.get("durations") if isinstance(raw, dict) else None
    if not isinstance(durations, dict):
        return {}
    hints: dict[str, float] = {}
    for test_id, seconds in durations.items():
        if isinstance(test_id, str) and isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0:
            hints[test_id] = float(seconds)
    return hints


def partition_groups(
    groups: list[list[str]],
    workers: int,
    hints: dict[str, float] | None = None,
) -> list[list[str]]:
    """Pack atomic test groups into `<= workers` persistent non-empty shards.

    When `hints` is non-empty, applies longest-processing-time-first (LPT) bin
    packing using conservative max-hint fallback for unknown tests. Without
    hints, falls back to largest-group-first round-robin by count.
    """
    if workers < 1:
        raise ValueError("workers must be >= 1")
    if not groups:
        return []
    shard_count = min(workers, len(groups))
    shards: list[list[str]] = [[] for _ in range(shard_count)]

    if hints:
        default_unit = max(hints.values(), default=1.0)

        def group_weight(group: list[str]) -> float:
            return sum(hints.get(test_id, default_unit) for test_id in group)

        ordered = sorted(groups, key=lambda g: (-group_weight(g), -len(g), g[0]))
        shard_weights = [0.0] * shard_count
        for group in ordered:
            lightest = min(range(shard_count), key=lambda idx: (shard_weights[idx], len(shards[idx]), idx))
            shards[lightest].extend(group)
            shard_weights[lightest] += group_weight(group)
    else:
        ordered = sorted(groups, key=lambda g: (-len(g), g[0]))
        for group in ordered:
            lightest = min(range(shard_count), key=lambda idx: len(shards[idx]))
            shards[lightest].extend(group)

    return [shard for shard in shards if shard]


def _run_shard(shard_idx: int, test_ids: list[str], python_exe: str) -> dict[str, Any]:
    started = time.monotonic()
    cmd = [python_exe, "-m", "unittest", *test_ids]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    elapsed = round(time.monotonic() - started, 2)
    return {
        "shard": shard_idx,
        "test_count": len(test_ids),
        "returncode": proc.returncode,
        "elapsed_sec": elapsed,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run unittest modules in parallel subprocess shards.")
    parser.add_argument(
        "--workers",
        type=int,
        default=max(1, min(4, os.cpu_count() or 1)),
        help="Maximum parallel worker subprocesses (default: min(4, cpu_count)).",
    )
    parser.add_argument(
        "--durations-file",
        type=pathlib.Path,
        default=DEFAULT_DURATIONS_FILE,
        help="Optional JSON duration hints used only for LPT shard balancing.",
    )
    parser.add_argument("targets", nargs="+", help="Test file paths or dotted module names.")
    args = parser.parse_args(argv)

    if str(pathlib.Path.cwd()) not in sys.path:
        sys.path.insert(0, str(pathlib.Path.cwd()))

    groups = discover_test_groups(args.targets)
    total_tests = sum(len(g) for g in groups)
    if total_tests == 0:
        print("FAIL run-parallel-unittest: discovered 0 tests (fail-closed)", file=sys.stderr)
        return 1

    hints = load_duration_hints(args.durations_file)
    shards = partition_groups(groups, max(1, args.workers), hints=hints)
    started_all = time.monotonic()
    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(shards)) as pool:
        futures = [
            pool.submit(_run_shard, idx, shard, sys.executable)
            for idx, shard in enumerate(shards, start=1)
        ]
        for fut in concurrent.futures.as_completed(futures):
            results.append(fut.result())

    results.sort(key=lambda r: r["shard"])
    executed = sum(r["test_count"] for r in results)
    failed = [r for r in results if r["returncode"] != 0]
    elapsed_all = round(time.monotonic() - started_all, 2)

    for res in results:
        status = "OK" if res["returncode"] == 0 else f"FAIL(rc={res['returncode']})"
        print(
            f"[parallel-unittest] shard {res['shard']}/{len(shards)}: "
            f"{res['test_count']} tests in {res['elapsed_sec']}s -> {status}",
            flush=True,
        )
        if res["returncode"] != 0:
            if res["stdout"]:
                sys.stderr.write(res["stdout"])
            if res["stderr"]:
                sys.stderr.write(res["stderr"])

    if executed != total_tests:
        print(
            f"FAIL run-parallel-unittest: executed {executed} of {total_tests} discovered tests (fail-closed)",
            file=sys.stderr,
        )
        return 1

    if failed:
        print(
            f"FAIL run-parallel-unittest: {len(failed)}/{len(shards)} shard(s) failed "
            f"across {total_tests} tests in {elapsed_all}s",
            file=sys.stderr,
        )
        return 1

    print(
        f"OK run-parallel-unittest: {total_tests} tests across {len(shards)} shards in {elapsed_all}s",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
