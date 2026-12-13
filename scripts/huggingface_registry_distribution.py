#!/usr/bin/env python3
"""Stage, publish, and independently verify the Registry Dataset distribution."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "datapan.huggingface-distribution.v1"
DEFAULT_DATASET = "StatPan/datapan-registry"
INDEX_NAME = ".datapan-hf-artifacts.json"
POINTER_PATH = "release/distribution-manifest.json"
SOURCE_REGISTRY_PATH = "data/data-go-kr.registry.json"
SOURCE_POLICY_PATH = "policy/release-receipt-admission.json"
SIDECAR_ERROR = 3


class DistributionError(RuntimeError):
    pass


def load_object(path: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DistributionError(f"cannot read {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise DistributionError(f"{path} must contain a JSON object")
    return value


def sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relative(value: str) -> pathlib.PurePosixPath:
    path = pathlib.PurePosixPath(value)
    if path.is_absolute() or not value or ".." in path.parts or "\\" in value:
        raise DistributionError(f"unsafe distribution path: {value}")
    return path


def artifact(path: pathlib.Path, remote: str, kind: str) -> dict[str, Any]:
    if not path.is_file():
        raise DistributionError(f"artifact is missing: {path}")
    size = path.stat().st_size
    if size < 1:
        raise DistributionError(f"artifact is empty: {path}")
    return {"path": safe_relative(remote).as_posix(), "kind": kind, "bytes": size, "sha256": sha256(path)}


def verify_local(path: pathlib.Path, record: dict[str, Any]) -> None:
    if not path.is_file():
        raise DistributionError(f"artifact is missing: {path}")
    if path.stat().st_size != record.get("bytes"):
        raise DistributionError(f"artifact byte mismatch: {record.get('path')}")
    if sha256(path) != record.get("sha256"):
        raise DistributionError(f"artifact SHA-256 mismatch: {record.get('path')}")


def stage(manifest_path: pathlib.Path, output: pathlib.Path, extras: list[str]) -> dict[str, Any]:
    manifest = load_object(manifest_path)
    records = manifest.get("artifacts")
    if manifest.get("schema_version") != "datapan.release-manifest.v1" or not isinstance(records, list):
        raise DistributionError("unsupported canonical release manifest")
    root = manifest_path.parent.resolve()
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)
    staged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            raise DistributionError("release manifest artifact must be an object")
        remote, kind = record.get("path"), record.get("kind")
        if not isinstance(remote, str) or not isinstance(kind, str):
            raise DistributionError("release manifest artifact is missing path or kind")
        safe_relative(remote)
        source = root / pathlib.Path(remote)
        verify_local(source, record)
        destination = output / pathlib.Path(remote)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        staged.append(artifact(destination, remote, kind))
        seen.add(remote)
    release_manifest_remote = "manifest.json"
    destination = output / release_manifest_remote
    shutil.copyfile(manifest_path, destination)
    release_manifest = artifact(destination, release_manifest_remote, "release_manifest")
    for item in extras:
        if "=" not in item:
            raise DistributionError("--extra must use REMOTE=LOCAL")
        remote, local = item.split("=", 1)
        safe_relative(remote)
        if remote in seen or remote == release_manifest_remote:
            raise DistributionError(f"duplicate distribution path: {remote}")
        source = pathlib.Path(local)
        if not source.is_file():
            raise DistributionError(f"artifact is missing: {source}")
        destination = output / pathlib.Path(remote)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        staged.append(artifact(destination, remote, "distribution_asset"))
        seen.add(remote)
    staged.sort(key=lambda item: item["path"])
    index = {"release_manifest": release_manifest, "artifact_count": len(staged), "artifacts": staged}
    (output / INDEX_NAME).write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return index


def finalize(stage_dir: pathlib.Path, dataset: str, revision: str, output: pathlib.Path | None = None) -> dict[str, Any]:
    if len(revision) != 40 or any(char not in "0123456789abcdef" for char in revision):
        raise DistributionError("payload revision must be a full immutable commit SHA")
    if len(dataset.split("/")) != 2 or any(not part for part in dataset.split("/")):
        raise DistributionError("dataset ID must be OWNER/NAME")
    index = load_object(stage_dir / INDEX_NAME)
    records = index.get("artifacts")
    if not isinstance(records, list) or index.get("artifact_count") != len(records):
        raise DistributionError("staged artifact index count mismatch")
    for record in records:
        verify_local(stage_dir / pathlib.Path(record["path"]), record)
    release_manifest = index.get("release_manifest")
    if not isinstance(release_manifest, dict):
        raise DistributionError("staged release manifest identity is missing")
    verify_local(stage_dir / pathlib.Path(release_manifest["path"]), release_manifest)
    pointer = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "dataset": {"id": dataset, "revision": revision},
        "release_manifest": release_manifest,
        "artifact_count": len(records),
        "artifacts": records,
    }
    target = output or stage_dir / POINTER_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(pointer, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return pointer


def resolve_url(dataset: str, revision: str, path: str) -> str:
    return f"https://huggingface.co/datasets/{dataset}/resolve/{revision}/{path}"


def download(url: str, destination: pathlib.Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "datapan-registry-distribution/1"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response, destination.open("wb") as output:
            shutil.copyfileobj(response, output, length=1024 * 1024)
    except (OSError, urllib.error.URLError) as exc:
        raise DistributionError(f"download failed for {url}: {exc}") from exc


def required_artifact(value: str) -> tuple[str, str]:
    if "=" not in value:
        raise DistributionError("--require-artifact must use PATH=SHA256")
    path, expected_sha256 = value.split("=", 1)
    path = safe_relative(path).as_posix()
    if len(expected_sha256) != 64 or any(char not in "0123456789abcdef" for char in expected_sha256):
        raise DistributionError("required artifact SHA-256 must be 64 lowercase hexadecimal characters")
    return path, expected_sha256


def validate_remote_pointer(
    pointer: dict[str, Any],
    expected_revision: str | None,
    required: list[str],
) -> tuple[str, str, list[dict[str, Any]]]:
    if pointer.get("schema_version") != SCHEMA_VERSION:
        raise DistributionError("unsupported Hugging Face distribution manifest")
    dataset = pointer.get("dataset")
    records = pointer.get("artifacts")
    if not isinstance(dataset, dict) or not isinstance(records, list):
        raise DistributionError("distribution manifest is missing dataset or artifacts")
    revision, dataset_id = dataset.get("revision"), dataset.get("id")
    if (
        not isinstance(revision, str)
        or len(revision) != 40
        or any(char not in "0123456789abcdef" for char in revision)
        or revision == "0" * 40
    ):
        raise DistributionError("distribution manifest is missing a nonzero immutable revision")
    if expected_revision is not None:
        if (
            len(expected_revision) != 40
            or any(char not in "0123456789abcdef" for char in expected_revision)
            or expected_revision == "0" * 40
        ):
            raise DistributionError("expected revision must be a full nonzero immutable commit SHA")
        if revision != expected_revision:
            raise DistributionError(f"payload revision mismatch: {revision} != {expected_revision}")
    if not isinstance(dataset_id, str) or len(dataset_id.split("/")) != 2:
        raise DistributionError("distribution manifest dataset ID is invalid")
    if pointer.get("artifact_count") != len(records):
        raise DistributionError("distribution manifest artifact count mismatch")
    release_manifest = pointer.get("release_manifest")
    all_records = [release_manifest, *records]
    by_path: dict[str, dict[str, Any]] = {}
    for record in all_records:
        if not isinstance(record, dict):
            raise DistributionError("distribution artifact must be an object")
        remote = safe_relative(record.get("path", "")).as_posix()
        if remote in by_path:
            raise DistributionError(f"duplicate distribution artifact: {remote}")
        by_path[remote] = record
    for requirement in required:
        path, expected_sha256 = required_artifact(requirement)
        record = by_path.get(path)
        if record is None:
            raise DistributionError(f"required distribution artifact is missing: {path}")
        if record.get("sha256") != expected_sha256:
            raise DistributionError(f"required distribution artifact identity mismatch: {path}")
    return dataset_id, revision, all_records


def verify_payload(pointer: dict[str, Any], expected_revision: str | None, required: list[str]) -> tuple[str, str, int]:
    dataset_id, revision, records = validate_remote_pointer(pointer, expected_revision, required)
    with tempfile.TemporaryDirectory() as raw:
        # The immutable revision is used without credentials. Verify and release
        # each scratch file before downloading the next large artifact.
        target = pathlib.Path(raw) / "artifact"
        for record in records:
            remote = safe_relative(record.get("path", "")).as_posix()
            download(resolve_url(dataset_id, revision, remote), target)
            verify_local(target, record)
    return dataset_id, revision, len(records) - 1


def verify_remote(
    pointer_url: str,
    expected_revision: str | None = None,
    required: list[str] | None = None,
    *, expected_pointer_revision: str | None = None,
) -> dict[str, Any]:
    result, _, _ = read_remote(pointer_url, expected_revision, required, expected_pointer_revision)
    return result


def read_remote(
    pointer_url: str,
    expected_revision: str | None,
    required: list[str] | None,
    expected_pointer_revision: str | None,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    with tempfile.TemporaryDirectory() as raw:
        pointer_path = pathlib.Path(raw) / "pointer.json"
        download(pointer_url, pointer_path)
        pointer = load_object(pointer_path)
        pointer_sha256 = sha256(pointer_path)
        if expected_pointer_revision is not None:
            if not re.fullmatch(r"[a-f0-9]{40}", expected_pointer_revision):
                raise DistributionError("invalid immutable pointer commit")
            immutable = pathlib.Path(raw) / "immutable-pointer.json"
            download(resolve_url(DEFAULT_DATASET, expected_pointer_revision, POINTER_PATH), immutable)
            dataset = pointer.get("dataset")
            if (immutable.read_bytes() != pointer_path.read_bytes() or not isinstance(dataset, dict)
                    or dataset.get("id") != DEFAULT_DATASET):
                raise DistributionError("stable pointer differs from the immutable pointer commit")
    dataset_id, revision, count = verify_payload(pointer, expected_revision, required or [])
    result = {
        "status": "verified",
        "dataset": dataset_id,
        "revision": revision,
        "artifacts": count,
        "release_manifest": "verified",
    }
    return result, pointer, pointer_sha256


def source_blob(revision: str, path: str) -> bytes:
    try:
        return subprocess.check_output(["git", "show", f"{revision}:{path}"], stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise DistributionError("bound source blob is unavailable") from exc


def write_anonymous_sidecar(
    output: pathlib.Path,
    source_binding: pathlib.Path,
    schema_path: pathlib.Path,
    pointer: dict[str, Any],
    pointer_sha256: str,
    verified_at: datetime,
) -> None:
    """Project a completed full readback into the redacted admission schema."""
    import jsonschema
    from referencing import Registry

    source = load_object(source_binding)
    revision = source.get("source_sha")
    if (source.get("status") != "bound" or source.get("repository") != DEFAULT_DATASET
            or not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision)
            or revision == "0" * 40):
        raise DistributionError("invalid publication source binding")
    manifest_bytes = source_blob(revision, "manifest.json")
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    remote_manifest = pointer["release_manifest"]  # Downloaded and checked in verify_payload.
    if (manifest_digest != source.get("manifest_sha256") or remote_manifest["path"] != "manifest.json"
            or manifest_digest != remote_manifest["sha256"] or len(manifest_bytes) != remote_manifest["bytes"]):
        raise DistributionError("remote payload manifest does not match the exact source manifest")

    manifest = json.loads(manifest_bytes)
    remote_artifacts = {record["path"]: record for record in pointer["artifacts"]}
    if manifest["source_registry"] != SOURCE_REGISTRY_PATH:
        raise DistributionError("source manifest does not name the canonical Registry path")
    registry_records = [record for record in manifest["artifacts"] if record["path"] == SOURCE_REGISTRY_PATH]
    if len(registry_records) != 1 or registry_records[0].get("kind") != "registry":
        raise DistributionError("source manifest does not bind exactly one canonical Registry artifact")
    if remote_artifacts.get(SOURCE_REGISTRY_PATH, {}).get("kind") != "registry":
        raise DistributionError("verified payload is missing the canonical Registry artifact kind")
    for record in manifest["artifacts"]:
        remote = remote_artifacts.get(record["path"])
        if remote is None or any(remote[key] != record[key] for key in ("bytes", "sha256")):
            raise DistributionError("verified payload does not match the source manifest inventory")

    sidecar = {
        "verified_at": verified_at.isoformat().replace("+00:00", "Z"),
        "binding": {
            "dataset": pointer["dataset"]["id"],
            "pointer_path": POINTER_PATH,
            "pointer_sha256": pointer_sha256,
            "payload_revision": pointer["dataset"]["revision"],
            "payload_manifest_sha256": remote_manifest["sha256"],
            "registry_revision": revision,
            "registry_manifest_sha256": manifest_digest,
            "registry_source_sha256": registry_records[0]["sha256"],
            "registry_policy_sha256": hashlib.sha256(source_blob(revision, SOURCE_POLICY_PATH)).hexdigest(),
        },
    }
    # Canonical UTF-8 JSON with sorted keys, no whitespace, and no receipt_sha256 member.
    encoded = json.dumps(sidecar, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sidecar["receipt_sha256"] = hashlib.sha256(encoded).hexdigest()
    schema = {"$defs": load_object(schema_path)["$defs"], "$ref": "#/$defs/anonymousVerification"}
    # All references must resolve inside the trusted schema; never retrieve a remote schema.
    if not jsonschema.Draft202012Validator(schema, registry=Registry()).is_valid(sidecar):
        raise DistributionError("anonymous sidecar does not match the redacted schema")
    target = output.with_suffix(".tmp")
    target.write_text(json.dumps(sidecar, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    target.replace(output)


def publish(stage_dir: pathlib.Path, dataset: str, token: str, *, preserve_pointer: pathlib.Path | None = None) -> dict[str, Any]:
    if not token:
        raise DistributionError("HF_TOKEN is required for publication")
    try:
        from huggingface_hub import HfApi
    except ImportError as exc:
        raise DistributionError("huggingface_hub is required for publication") from exc
    api = HfApi(token=token)
    api.create_repo(repo_id=dataset, repo_type="dataset", exist_ok=True)
    extra = {}
    if preserve_pointer is not None:
        parent = str(api.repo_info(repo_id=dataset, repo_type="dataset").sha)
        if not re.fullmatch(r"[a-f0-9]{40}", parent):
            raise DistributionError("last-good pointer revision unavailable")
        download(resolve_url(dataset, parent, POINTER_PATH), preserve_pointer)
        old_dataset, _, _ = validate_remote_pointer(load_object(preserve_pointer), None, [])
        if old_dataset != dataset:
            raise DistributionError("last-good pointer dataset mismatch")
        extra["parent_commit"] = parent
    payload = api.upload_folder(
        repo_id=dataset,
        repo_type="dataset",
        folder_path=str(stage_dir),
        ignore_patterns=[INDEX_NAME, POINTER_PATH],
        commit_message="Publish verified Datapan Registry payload",
        **extra,
    )
    revision = str(payload.oid)
    pointer = finalize(stage_dir, dataset, revision)
    # Never expose a pointer to an inaccessible or corrupt immutable payload.
    # CAS also prevents overwriting a concurrent writer's newer pointer.
    verify_payload(pointer, revision, [])
    pointer_commit = api.upload_file(
        repo_id=dataset,
        repo_type="dataset",
        path_or_fileobj=str(stage_dir / POINTER_PATH),
        path_in_repo=POINTER_PATH,
        parent_commit=revision,
        commit_message=f"Point Registry distribution to {revision}",
    )
    return {"status": "published", "dataset": dataset, "payload_revision": revision, "pointer_revision": str(pointer_commit.oid), "artifacts": pointer["artifact_count"]}


def restore_pointer(pointer_path: pathlib.Path, receipt: dict[str, Any], token: str) -> dict[str, str]:
    """Roll back only the pointer commit just made by this publisher."""
    from huggingface_hub import HfApi

    revision = receipt.get("pointer_revision")
    if (not token or receipt.get("dataset") != DEFAULT_DATASET or receipt.get("status") != "published"
            or not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision)):
        raise DistributionError("publisher rollback identity invalid")
    dataset, _, _ = validate_remote_pointer(load_object(pointer_path), None, [])
    if dataset != DEFAULT_DATASET:
        raise DistributionError("publisher rollback dataset mismatch")
    restore = HfApi(token=token).upload_file(repo_id=dataset, repo_type="dataset", path_in_repo=POINTER_PATH,
                                            path_or_fileobj=str(pointer_path), parent_commit=revision,
                                            commit_message="Restore last-good Registry pointer after failed read-back")
    restored = str(restore.oid)
    with tempfile.TemporaryDirectory() as root:
        readback = pathlib.Path(root) / "pointer.json"
        download(resolve_url(dataset, restored, POINTER_PATH), readback)
        if readback.read_bytes() != pointer_path.read_bytes():
            raise DistributionError("last-good pointer restore read-back mismatch")
    return {"status": "restored", "pointer_revision": restored}


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    stage_parser = sub.add_parser("stage")
    stage_parser.add_argument("--manifest", type=pathlib.Path, default=pathlib.Path("manifest.json"))
    stage_parser.add_argument("--output", type=pathlib.Path, required=True)
    stage_parser.add_argument("--extra", action="append", default=[])
    finalize_parser = sub.add_parser("finalize")
    finalize_parser.add_argument("--stage", type=pathlib.Path, required=True)
    finalize_parser.add_argument("--dataset", default=DEFAULT_DATASET)
    finalize_parser.add_argument("--revision", required=True)
    verify_parser = sub.add_parser("verify-remote")
    verify_parser.add_argument("--pointer-url", default=f"https://huggingface.co/datasets/{DEFAULT_DATASET}/resolve/main/{POINTER_PATH}")
    verify_parser.add_argument("--expected-revision")
    verify_parser.add_argument("--expected-pointer-revision")
    verify_parser.add_argument("--require-artifact", action="append", default=[])
    verify_parser.add_argument("--anonymous-sidecar", type=pathlib.Path)
    verify_parser.add_argument("--source-binding", type=pathlib.Path)
    verify_parser.add_argument("--admission-schema", type=pathlib.Path)
    publish_parser = sub.add_parser("publish")
    publish_parser.add_argument("--stage", type=pathlib.Path, required=True)
    publish_parser.add_argument("--dataset", default=DEFAULT_DATASET)
    publish_parser.add_argument("--preserve-pointer", type=pathlib.Path)
    restore_parser = sub.add_parser("restore-pointer")
    restore_parser.add_argument("--previous", type=pathlib.Path, required=True)
    restore_parser.add_argument("--publication", type=pathlib.Path, required=True)
    try:
        args = parser.parse_args()
        if args.command == "stage":
            result = stage(args.manifest, args.output, args.extra)
        elif args.command == "finalize":
            result = finalize(args.stage, args.dataset, args.revision)
        elif args.command == "verify-remote":
            sidecar_args = (args.anonymous_sidecar, args.source_binding, args.admission_schema)
            if any(sidecar_args) and not (
                all(sidecar_args) and args.expected_revision and args.expected_pointer_revision
                and args.expected_pointer_revision != "0" * 40
                and args.pointer_url == resolve_url(DEFAULT_DATASET, "main", POINTER_PATH)
            ):
                parser.error("anonymous sidecar requires a bound source, trusted schema, and exact public revisions")
            sidecar_clear = True
            if args.anonymous_sidecar:
                try:
                    args.anonymous_sidecar.unlink(missing_ok=True)
                except OSError:
                    # Still perform the actual public readback. Never admit or overwrite stale evidence.
                    sidecar_clear = False
            result, pointer, pointer_sha256 = read_remote(
                args.pointer_url, args.expected_revision, args.require_artifact, args.expected_pointer_revision,
            )
            if args.anonymous_sidecar:
                verified_at = datetime.now(timezone.utc)
                try:
                    if not sidecar_clear:
                        raise DistributionError("stale sidecar could not be removed")
                    write_anonymous_sidecar(*sidecar_args, pointer, pointer_sha256, verified_at)
                except Exception:
                    # This is the sidecar-only boundary, after successful public readback. Even schema
                    # resolution or filesystem errors block upload without signaling pointer failure.
                    print(json.dumps(result, sort_keys=True))
                    print("anonymous readback succeeded but no admission sidecar could be produced", file=sys.stderr)
                    return SIDECAR_ERROR
        elif args.command == "restore-pointer":
            result = restore_pointer(args.previous, load_object(args.publication), os.environ.get("HF_TOKEN", ""))
        else:
            result = publish(args.stage, args.dataset, os.environ.get("HF_TOKEN", ""), preserve_pointer=args.preserve_pointer)
    except DistributionError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
