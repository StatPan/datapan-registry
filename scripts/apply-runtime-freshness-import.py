#!/usr/bin/env python3
"""Apply a freshness import transactionally through an isolated Git worktree."""

from __future__ import annotations

import argparse
import json
import hashlib
import os
import pathlib
import runpy
import shutil
import subprocess
import sys
import tempfile
from typing import Any

import jsonschema

SCRIPTS = str(pathlib.Path(__file__).resolve().parent)
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from runtime_freshness_historical_import import (  # noqa: E402
    is_historical, snapshot_bundle, validate_archive,
)


def load(path: pathlib.Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain an object")
    return value


def execute(command: list[str], *, cwd: pathlib.Path, capture: bool = False, env: dict[str, str] | None = None) -> str:
    environment = os.environ.copy()
    if env:
        environment.update(env)
    result = subprocess.run(command, cwd=cwd, check=True, text=True, stdout=subprocess.PIPE if capture else None, env=environment)
    return result.stdout if capture else ""


def require_clean(root: pathlib.Path) -> None:
    status = execute(["git", "status", "--porcelain"], cwd=root, capture=True)
    if status.strip():
        raise ValueError("transaction requires a clean worktree")


def run_pipeline(
    worktree: pathlib.Path,
    report: pathlib.Path,
    run_receipt: pathlib.Path,
    datapan_command: str,
    import_receipt: pathlib.Path,
    admission: pathlib.Path,
    producer: dict[str, str],
    proof_identity: dict[str, Any] | None = None,
    producer_bundle: pathlib.Path | None = None,
) -> dict[str, Any]:
    python = sys.executable
    bundle_args = ["--producer-bundle", str(producer_bundle)] if producer_bundle is not None else []
    input_python = [python, "-I", "-B"] if bundle_args else [python]
    proposal = pathlib.Path(".datapan/runtime-freshness/import-proposal.json")
    execute([
        *input_python, "scripts/import-runtime-freshness-run.py",
        "--report", str(report),
        "--receipt", str(run_receipt),
        "--datapan-command", datapan_command,
        "--proposal-output", proposal.as_posix(),
        "--apply", *bundle_args,
    ], cwd=worktree)
    recovery_command = [
        *input_python, "scripts/project-runtime-freshness-recovery.py", "--report", str(report),
        "--run-receipt", str(run_receipt), "--receipt-output", import_receipt.as_posix(), *bundle_args,
    ]
    execute(recovery_command, cwd=worktree)
    admission_command = [
        *input_python, "scripts/generate-runtime-freshness-import-admission.py",
        "--root", ".",
        "--proposal", proposal.as_posix(),
        "--report", str(report),
        "--receipt", str(run_receipt),
        "--import-receipt", import_receipt.as_posix(),
        "--producer-repository", producer["repository"],
        "--producer-revision", producer["revision"],
        "--producer-run-id", producer["run_id"],
        "--producer-run-url", producer["run_url"],
        "--output", admission.as_posix(),
    ]
    execute(admission_command, cwd=worktree)
    if proof_identity is not None:
        from runtime_freshness_import_proof import path_for, proof_for

        proof = worktree / path_for(producer["run_id"])
        proof.parent.mkdir(parents=True, exist_ok=True)
        value = proof_for((worktree / admission).read_bytes(), (worktree / import_receipt).read_bytes(), **proof_identity)
        proof.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    pointer = worktree / "data/data-go-kr.registry.json"
    pointer_bytes = pointer.read_bytes()
    try:
        execute([python, "scripts/materialize-canonical-registry.py"], cwd=worktree)
        execute([python, "scripts/generate-current-runtime-evidence-projection.py"], cwd=worktree)
        execute([python, "scripts/generate-runtime-evidence-growth.py"], cwd=worktree)
        # --write runs the full ledger check before accepting its fixed point.
        execute([python, "scripts/refresh-release-ledger-evidence.py", "--write"], cwd=worktree)
        execute([python, "scripts/validate-runtime-evidence-growth.py"], cwd=worktree)
        execute(recovery_command + ["--check"], cwd=worktree)
        execute(admission_command + ["--check"], cwd=worktree)
    finally:
        pointer.write_bytes(pointer_bytes)
    for cache in worktree.rglob("__pycache__"):
        shutil.rmtree(cache)
    return load(worktree / proposal)


def validate_replay(
    *,
    worktree: pathlib.Path,
    report: pathlib.Path,
    run_receipt: pathlib.Path,
    import_receipt: pathlib.Path,
    admission: pathlib.Path,
    producer: dict[str, str],
) -> dict[str, Any] | None:
    path = worktree / admission
    if not path.exists():
        return None
    value = load(path)
    schema = load(worktree / "schemas/datapan.runtime-freshness-import-admission.v1.schema.json")
    jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(value)
    inputs = value.get("inputs")
    admitted_producer = value.get("producer")
    if not isinstance(inputs, dict) or not isinstance(admitted_producer, dict):
        raise ValueError("existing admission is malformed")
    expected = {
        "repository": producer["repository"],
        "revision": producer["revision"],
        "run_id": producer["run_id"],
        "run_url": producer["run_url"],
    }
    if value.get("run_id") != producer["run_id"] or admitted_producer != expected:
        raise ValueError("run id already admitted with different producer identity")
    if (
        inputs.get("sanitized_report_sha256") != hashlib.sha256(report.read_bytes()).hexdigest()
        or inputs.get("run_receipt_sha256") != hashlib.sha256(run_receipt.read_bytes()).hexdigest()
    ):
        raise ValueError("run id already admitted with different artifact bytes")
    linked = inputs.get("import_receipt")
    if not isinstance(linked, dict) or linked.get("path") != import_receipt.as_posix():
        raise ValueError("existing admission import receipt path is stale")
    linked_path = worktree / import_receipt
    if not linked_path.is_file() or linked.get("sha256") != hashlib.sha256(linked_path.read_bytes()).hexdigest():
        raise ValueError("existing admission import receipt digest is stale")
    return value


def historical_paths(run_id: str, admission: pathlib.Path, import_receipt: pathlib.Path) -> tuple[pathlib.Path, ...]:
    from runtime_freshness_import_proof import path_for

    if (admission != pathlib.Path(f"reports/runtime-freshness-import-admissions/{run_id}.json")
            or import_receipt != pathlib.Path(f"reports/runtime-freshness-imports/{run_id}.json")):
        raise ValueError("historical_admission_paths_invalid")
    return path_for(run_id), admission, import_receipt


def historical_git(root: pathlib.Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-replace-objects", *args], cwd=root, stderr=subprocess.DEVNULL,
    )


def validate_new_historical_admission(
    root: pathlib.Path, worktree: pathlib.Path, source_revision: str, paths: tuple[pathlib.Path, ...],
) -> None:
    try:
        if historical_git(worktree, "rev-parse", "--is-shallow-repository").strip() != b"false":
            raise ValueError("historical admission needs full first-parent history")
        previous = historical_git(worktree, "log", "--first-parent", "--full-history", "-m", "--no-renames",
                                  "--format=%H", "-1", source_revision, "--", *(path.as_posix() for path in paths))
        if previous or any(os.path.lexists(base / path) for base in (root, worktree) for path in paths):
            raise ValueError("historical admission has existing or removed evidence")
    except (OSError, ValueError, subprocess.CalledProcessError):
        raise ValueError("historical_admission_history_rejected") from None


def validate_historical_replay_proof(
    worktree: pathlib.Path, run_id: str, admission: pathlib.Path, import_receipt: pathlib.Path,
    proof_identity: dict[str, Any],
) -> None:
    from runtime_freshness_import_proof import validate

    def git(*args: str) -> bytes:
        return historical_git(worktree, *args)

    def single_introduction(path: pathlib.Path) -> str:
        introductions = git("log", "--first-parent", "--full-history", "-m", "--no-renames",
                            "--diff-filter=A", "--format=%H", "HEAD", "--", path.as_posix()).splitlines()
        if len(introductions) != 1:
            raise ValueError("ambiguous historical proof introduction")
        return introductions[0].decode("ascii")

    try:
        if git("rev-parse", "--is-shallow-repository").strip() != b"false":
            raise ValueError("historical replay needs complete first-parent history")
        paths = historical_paths(run_id, admission, import_receipt)
        proof_path = paths[0]
        introduced = single_introduction(admission)
        if any(single_introduction(path) != introduced for path in (proof_path, import_receipt)):
            raise ValueError("historical admission and proof introduced separately")
        parents = git("show", "--no-patch", "--format=%P", introduced).decode("ascii").split()
        if len(parents) != 1:
            raise ValueError("historical fast-forward import must have a single introducing parent")
        originals = [git("show", f"{introduced}:{path.as_posix()}")
                     for path in paths]
        if originals != [(worktree / path).read_bytes() for path in paths]:
            raise ValueError("historical replay no longer matches immutable introduction")
        proof, original_admission, original_receipt = originals
        validate(proof, original_admission, original_receipt, expected_base=parents[0])
        record = json.loads(proof)
        if any(record[key] != proof_identity[key] for key in ("run_attempt", "artifact_sha256")):
            raise ValueError("historical_replay_producer_mismatch")
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
        raise ValueError("historical_replay_proof_rejected") from None


def apply_transaction(
    root: pathlib.Path,
    report: pathlib.Path,
    run_receipt: pathlib.Path,
    datapan_command: str,
    import_receipt: pathlib.Path,
    admission: pathlib.Path,
    producer: dict[str, str],
    proof_identity: dict[str, Any] | None = None,
    producer_bundle: pathlib.Path | None = None,
) -> dict[str, Any]:
    require_clean(root)
    report, run_receipt = report.resolve(), run_receipt.resolve()
    with tempfile.TemporaryDirectory(prefix="datapan-runtime-import-") as directory:
        target = pathlib.Path(directory)
        historical = is_historical(producer["run_id"])
        paths = historical_paths(producer["run_id"], admission, import_receipt) if historical else ()
        snapshot = None
        if producer_bundle is not None:
            snapshot = target / "producer"
            snapshot_bundle(producer_bundle, snapshot)
            report, run_receipt = validate_archive(snapshot, report, run_receipt, producer, proof_identity)
        elif historical:
            raise ValueError("historical_producer_evidence_missing")
        source_revision = "HEAD"
        if historical and snapshot is not None:
            importer = runpy.run_path(str(pathlib.Path(SCRIPTS) / "import-runtime-freshness-run.py"))
            importer["validate_input"](report, run_receipt, load(report), load(run_receipt), snapshot)
            source_revision = execute(["git", "rev-parse", "HEAD"], cwd=root, capture=True).strip()
            if proof_identity is None or proof_identity.get("base_sha") != source_revision:
                raise ValueError("historical_transaction_base_mismatch")
        worktree = target / "worktree"
        execute(
            ["git", "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", str(worktree), source_revision],
            cwd=root,
            env={"GIT_LFS_SKIP_SMUDGE": "1"},
        )
        try:
            existing = validate_replay(
                worktree=worktree,
                report=report,
                run_receipt=run_receipt,
                import_receipt=import_receipt,
                admission=admission,
                producer=producer,
            )
            if existing is not None:
                if historical:
                    assert proof_identity is not None  # Required and checked by validate_archive.
                    validate_historical_replay_proof(worktree, producer["run_id"], admission, import_receipt, proof_identity)
                return {
                    "status": "no_change",
                    "run_id": existing["run_id"],
                    "outcome": existing["outcome"],
                    "admission_sha256": hashlib.sha256((worktree / admission).read_bytes()).hexdigest(),
                    "changed_files": [],
                }
            if historical:
                validate_new_historical_admission(root, worktree, source_revision, paths)
            pipeline_args = {"proof_identity": proof_identity} if proof_identity is not None else {}
            if snapshot is not None:
                pipeline_args["producer_bundle"] = snapshot
            proposal = run_pipeline(worktree, report, run_receipt, datapan_command, import_receipt, admission, producer, **pipeline_args)
            execute(["git", "add", "-N", "."], cwd=worktree)
            patch = execute(["git", "diff", "--binary", "--no-ext-diff", "HEAD"], cwd=worktree, capture=True)
            if not patch:
                raise ValueError("new run produced no durable admission change")
            changed = [line for line in execute(["git", "diff", "--name-only", "HEAD"], cwd=worktree, capture=True).splitlines() if line]
            if admission.as_posix() not in changed:
                raise ValueError("transaction patch does not contain the run admission")
            patch_path = pathlib.Path(directory) / "import.patch"
            patch_path.write_text(patch, encoding="utf-8")
            execute(["git", "apply", "--check", str(patch_path)], cwd=root)
            execute(["git", "apply", str(patch_path)], cwd=root)
            return {
                "status": "applied",
                "run_id": producer["run_id"],
                "outcome": "imported" if proposal["selected_new_results"] else "no_change",
                "admission_sha256": hashlib.sha256((worktree / admission).read_bytes()).hexdigest(),
                "changed_files": changed,
            }
        finally:
            execute(["git", "-c", "core.hooksPath=/dev/null", "worktree", "remove", "--force", str(worktree)], cwd=root)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=pathlib.Path, required=True)
    parser.add_argument("--run-receipt", type=pathlib.Path, required=True)
    parser.add_argument("--datapan-command", default="datapan")
    parser.add_argument("--import-receipt", type=pathlib.Path)
    parser.add_argument("--admission", type=pathlib.Path)
    parser.add_argument("--producer-repository", required=True)
    parser.add_argument("--producer-revision", required=True)
    parser.add_argument("--producer-run-url", required=True)
    parser.add_argument("--fast-forward-artifact-sha256")
    parser.add_argument("--fast-forward-run-attempt", type=int)
    parser.add_argument("--producer-bundle", type=pathlib.Path)
    args = parser.parse_args()
    try:
        root = pathlib.Path(execute(["git", "rev-parse", "--show-toplevel"], cwd=pathlib.Path.cwd(), capture=True).strip())
        receipt = load(args.run_receipt)
        run_id = str(receipt.get("run_id", ""))
        output = args.import_receipt or pathlib.Path("reports/runtime-freshness-imports") / f"{run_id}.json"
        admission = args.admission or pathlib.Path("reports/runtime-freshness-import-admissions") / f"{run_id}.json"
        producer = {
            "repository": args.producer_repository,
            "revision": args.producer_revision,
            "run_id": run_id,
            "run_url": args.producer_run_url,
        }
        proof_identity = None
        if args.fast_forward_artifact_sha256 is not None or args.fast_forward_run_attempt is not None:
            proof_identity = {
                "base_sha": execute(["git", "rev-parse", "HEAD"], cwd=root, capture=True).strip(),
                "artifact_sha256": args.fast_forward_artifact_sha256,
                "run_attempt": args.fast_forward_run_attempt,
            }
        result = apply_transaction(
            root, args.report, args.run_receipt, args.datapan_command, output, admission, producer,
            proof_identity, args.producer_bundle,
        )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL apply runtime freshness import: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
