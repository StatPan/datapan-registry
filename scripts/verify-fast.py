#!/usr/bin/env python3
"""Regenerate or byte-check the ordered release evidence in a scratch checkout."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable
from contextlib import ExitStack
from pathlib import Path

from release_generator_inventory import FAST_WRITE_BATCHES
from replay_workspace import ReplayInterrupted, replay_child, replay_workspace


ROOT = Path(__file__).resolve().parents[1]
MAX_PASSES = 5
REGISTRY_PATH = "data/data-go-kr.registry.json"
MAX_REGISTRY_POINTER_BYTES = 1024
SHA_RE = re.compile(r"[a-f0-9]{40}\Z")
SHA256_RE = re.compile(r"[a-f0-9]{64}\Z")


def validate_registry_git_pointer(root: Path) -> dict[str, object]:
    """Reject materialized or LFS-filtered registry blobs in the Git index."""
    records = []
    for line in git(root, "ls-files", "--stage", "-z", "--", REGISTRY_PATH).split(b"\0"):
        if not line:
            continue
        metadata, separator, path = line.partition(b"\t")
        parts = metadata.decode("ascii").split()
        if separator != b"\t" or path.decode("utf-8", errors="strict") != REGISTRY_PATH or len(parts) != 3:
            raise ValueError("registry Git index entry is malformed")
        mode, blob, stage = parts
        if mode != "100644" or stage != "0" or not SHA_RE.fullmatch(blob):
            raise ValueError("registry Git index entry must be one regular stage-0 blob")
        records.append(blob)
    if len(records) != 1:
        raise ValueError("registry Git index entry must be present exactly once")
    size = int(git(root, "cat-file", "-s", records[0]).decode("ascii").strip())
    if size <= 0 or size > MAX_REGISTRY_POINTER_BYTES:
        raise ValueError(f"registry Git blob must be a pointer no larger than {MAX_REGISTRY_POINTER_BYTES} bytes, got {size}")
    attributes = git(root, "check-attr", "--cached", "filter", "--", REGISTRY_PATH).decode("utf-8", errors="strict").strip()
    if attributes.endswith("filter: lfs"):
        raise ValueError("registry path must not use the Git LFS filter")
    pointer = git(root, "cat-file", "blob", records[0])
    try:
        lines = pointer.decode("ascii").splitlines()
    except UnicodeDecodeError as exc:
        raise ValueError("registry Git blob is not an ASCII pointer") from exc
    if (
        len(lines) != 3
        or lines[0] != "version https://huggingface.co/datasets/StatPan/datapan-registry/spec/v1"
        or not re.fullmatch(r"oid sha256:[a-f0-9]{64}", lines[1])
        or not re.fullmatch(r"size [1-9][0-9]*", lines[2])
    ):
        raise ValueError("registry Git blob is not a well-formed Hugging Face pointer (legacy Git LFS pointer is rejected)")
    pointer_sha = lines[1].removeprefix("oid sha256:")
    pointer_bytes = int(lines[2].removeprefix("size "))
    try:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("manifest.json is required for registry pointer validation") from exc
    matches = [
        row for row in manifest.get("artifacts", [])
        if isinstance(row, dict) and row.get("path") == REGISTRY_PATH and row.get("kind") == "registry"
    ]
    if len(matches) != 1 or matches[0].get("sha256") != pointer_sha or matches[0].get("bytes") != pointer_bytes:
        raise ValueError("registry pointer does not match the release manifest artifact")
    return {"blob": records[0], "bytes": pointer_bytes, "sha256": pointer_sha}


BOUNDED_UNITS = (
    "tests/test_verify_fast.py",
    "tests/test_replay_workspace.py",
    "tests/test_refresh_release_ledger_evidence.py",
    "tests/test_verify_release_gate_structure.py",
    "tests/test_classify_verify_release_scope.py",
    "tests/test_official_request_requiredness.py",
    "tests/test_validate_oss_governance.py",
    "tests/test_apply_runtime_freshness_import.py",
    "tests/test_catalogue_shadow.py",
    "tests/test_catalogue_absence_snapshot.py",
    "tests/test_catalogue_verified_promotion.py",
    "tests/test_build_health_live_admission.py",
    "tests/test_dataset_reuse.py",
    "tests/test_local_reviewer.py",
    "tests/test_request_astra_review.py",
    "tests/test_generate_health_coverage_inventory.py",
    "tests/test_health_coverage_inventory_refresh.py",
    "tests/test_validate_registry_endpoint_urls.py",
    "tests/test_check_scheduled_workflow_health.py",
    "tests/test_check_stale_base_policy.py",
    "tests/test_validate_release_report_artifacts.py",
)


def git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=root)


def tracked_files(root: Path) -> set[Path]:
    # Use working bytes (including edits to tracked files), but never copy
    # local-only credentials, caches, or other untracked state.
    raw = git(root, "ls-files", "-z", "--cached")
    return {Path(os.fsdecode(name)) for name in raw.split(b"\0") if name}


def copy_files(source: Path, target: Path, paths: Iterable[Path]) -> None:
    for path in paths:
        src, dst = source / path, target / path
        if src.is_symlink() or (src.exists() and not src.is_file()):
            raise ValueError(f"expected regular checkout file: {path}")
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)


def differs(before: Path, after: Path) -> bool:
    if before.is_file() != after.is_file():
        return True
    if not before.is_file():
        return False
    if before.stat().st_size != after.stat().st_size:
        return True
    with before.open("rb") as left, after.open("rb") as right:
        return any(chunk != right.read(len(chunk)) for chunk in iter(lambda: left.read(1024 * 1024), b""))


def changed_files(source: Path, generated: Path, paths: Iterable[Path]) -> list[Path]:
    return sorted(path for path in paths if differs(source / path, generated / path))


def contents(root: Path) -> set[Path]:
    return {p.relative_to(root) for p in root.rglob("*") if p.is_file()}


def generate_once(root: Path, env: dict[str, str]) -> bool:
    complete = True
    for batch in FAST_WRITE_BATCHES:
        with ExitStack() as children:
            running = []
            for command in batch:
                print(f"+ {command.label}", flush=True)
                argv = (sys.executable, *command.argv[1:])
                child = children.enter_context(replay_child(argv, cwd=root, env=env))
                running.append((command, child))
            # Keep the existing batch ordering and parallelism. Drain every
            # child before propagating an ordinary generator failure.
            results = [child.wait() for _, child in running]
            for (command, child), status in zip(running, results, strict=True):
                if status and not command.transient:
                    raise subprocess.CalledProcessError(status, child.args)
            complete = not any(results) and complete
    return complete


def verify_derived(root: Path, *, write: bool) -> int:
    with replay_workspace(prefix="registry-regen-") as tmp:
        paths = tracked_files(root)
        generated = tmp / "generated"
        generated.mkdir()
        copy_files(root, generated, paths)
        # Reuse local, read-only history for proof inputs. Relative paths and
        # generator writes are confined to the scratch working tree.
        env = {
            **os.environ,
            "GIT_DIR": os.fsdecode(git(root, "rev-parse", "--absolute-git-dir").rstrip(b"\n")),
            "GIT_WORK_TREE": str(generated),
            "GIT_OPTIONAL_LOCKS": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        baseline = root
        baseline_paths = paths
        for iteration in range(1, (MAX_PASSES if write else 1) + 1):
            print(f"== ordered generator pass {iteration} ==", flush=True)
            complete = generate_once(generated, env)
            actual_paths = contents(generated)
            drift = changed_files(root, generated, paths | actual_paths)
            if not write:
                drift = sorted(set(drift) | (actual_paths - paths))
                if drift:
                    print("Generated artifact drift:", file=sys.stderr)
                    for path in drift:
                        print(f"  {path.as_posix()}", file=sys.stderr)
                    print("Run `make regen`, review and include the generated diff, stage any new outputs, then rerun `make verify-fast`.", file=sys.stderr)
                if not complete:
                    print("An ordered generator failed; see the command output above.", file=sys.stderr)
                return int(bool(drift) or not complete)
            baseline_drift = drift if baseline == root else changed_files(baseline, generated, baseline_paths | actual_paths)
            if complete and not baseline_drift:
                copy_files(generated, root, drift)
                for path in drift:
                    if not (generated / path).is_file():
                        (root / path).unlink()
                    print(f"updated {path.as_posix()}")
                return 0
            if iteration < MAX_PASSES:
                if baseline != root:
                    shutil.rmtree(baseline)
                baseline = tmp / "previous"
                copy_files(generated, baseline, actual_paths)
                baseline_paths = actual_paths
    raise ValueError(f"derived artifacts did not converge after {MAX_PASSES} passes")


def lint_and_test(root: Path) -> None:
    # Syntax-lint all checkout Python files without creating pyc files.
    for path in sorted(tracked_files(root)):
        if path.suffix == ".py" and (root / path).is_file():
            compile((root / path).read_bytes(), str(path), "exec")
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    for args in (("scripts/validate-oss-governance.py",), ("-m", "unittest", *BOUNDED_UNITS)):
        subprocess.run((sys.executable, *args), cwd=root, env=env, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        validate_registry_git_pointer(ROOT)
        result = verify_derived(ROOT, write=args.write)
        if args.check and result == 0:
            print("ok generated artifacts match byte-for-byte", flush=True)
            lint_and_test(ROOT)
        return result
    except ReplayInterrupted as exc:
        print(exc, file=sys.stderr)
        return 128 + exc.signum
    except (OSError, ValueError, SyntaxError, subprocess.CalledProcessError) as exc:
        print(f"FAIL registry {'regen' if args.write else 'verify-fast'}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
