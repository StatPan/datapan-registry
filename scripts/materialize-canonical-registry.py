#!/usr/bin/env python3
"""Materialize the manifest-bound registry from an immutable Hugging Face revision."""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import shutil
import sys
import subprocess
import tempfile
import urllib.error
import urllib.request
import urllib.parse
from typing import Any

AVAILABILITY_EXIT = 20
INTEGRITY_EXIT = 21
HUGGINGFACE_POINTER_PREFIX = b"version https://huggingface.co/datasets/StatPan/datapan-registry/spec/v1\n"
LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1\n"
SUPPORTED_POINTER_PREFIXES = (HUGGINGFACE_POINTER_PREFIX, LFS_POINTER_PREFIX)
SUPPORTED_POINTER_VERSIONS = {
    HUGGINGFACE_POINTER_PREFIX.rstrip(b"\n").decode("ascii"),
    LFS_POINTER_PREFIX.rstrip(b"\n").decode("ascii"),
}
HUGGINGFACE_PREFIX = "https://huggingface.co/datasets/"
FULL_SHA = re.compile(r"^[a-f0-9]{40}$")


class AvailabilityError(RuntimeError):
    pass


class IntegrityError(RuntimeError):
    pass


def load_object(path: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IntegrityError(f"cannot read {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise IntegrityError(f"{path} must contain a JSON object")
    return value


def file_sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def registry_identity(manifest: dict[str, Any]) -> tuple[pathlib.Path, int, str]:
    source, artifacts = manifest.get("source_registry"), manifest.get("artifacts")
    if not isinstance(source, str) or not isinstance(artifacts, list):
        raise IntegrityError("manifest is missing source_registry or artifacts")
    matches = [item for item in artifacts if isinstance(item, dict) and item.get("path") == source]
    if len(matches) != 1:
        raise IntegrityError(f"manifest must bind exactly one source registry: {source}")
    size, digest = matches[0].get("bytes"), matches[0].get("sha256")
    if not isinstance(size, int) or size <= 0 or not isinstance(digest, str) or len(digest) != 64:
        raise IntegrityError("manifest registry artifact has invalid bytes or sha256")
    return pathlib.Path(source), size, digest


def validate(path: pathlib.Path, expected_bytes: int, expected_sha256: str) -> None:
    if not path.exists():
        raise IntegrityError(f"registry is missing: {path}")
    actual_bytes = path.stat().st_size
    if actual_bytes != expected_bytes:
        raise IntegrityError(f"registry bytes expected {expected_bytes}, got {actual_bytes}")
    actual_sha256 = file_sha256(path)
    if actual_sha256 != expected_sha256:
        raise IntegrityError(f"registry sha256 expected {expected_sha256}, got {actual_sha256}")


def huggingface_url(repository: str, revision: str, remote_path: str) -> str:
    return f"{HUGGINGFACE_PREFIX}{repository}/resolve/{revision}/{remote_path}?download=true"


def canonical_mirror(policy: dict[str, Any], registry_path: pathlib.Path, digest: str) -> tuple[str, dict[str, Any]]:
    mirror = policy.get("canonical_registry")
    if not isinstance(mirror, dict):
        raise IntegrityError("policy.canonical_registry must be an object")
    if mirror.get("provider") != "huggingface-dataset":
        raise IntegrityError("canonical registry backend must be huggingface-dataset")
    if mirror.get("manifest_sha256") != digest:
        raise IntegrityError("distribution policy is stale for the current manifest registry sha256")
    repository, revision, remote_path = mirror.get("repository"), mirror.get("revision"), mirror.get("path")
    if not all(isinstance(value, str) and value for value in (repository, revision, remote_path)):
        raise IntegrityError("distribution policy requires repository, revision, and path")
    if not FULL_SHA.fullmatch(revision) or revision == "0" * 40:
        raise IntegrityError("distribution revision must be a full nonzero immutable commit SHA")
    if remote_path != registry_path.as_posix():
        raise IntegrityError("distribution path must match manifest source_registry")
    return huggingface_url(repository, revision, remote_path), {
        "provider": "huggingface-dataset",
        "repository": repository,
        "revision": revision,
        "path": remote_path,
    }


def manifest_sha256(path: pathlib.Path) -> str:
    return file_sha256(path)


def preparation_backend(policy: dict[str, Any], registry_path: pathlib.Path) -> dict[str, Any]:
    backend = policy.get("preparation_backend")
    if not isinstance(backend, dict):
        raise IntegrityError("policy.preparation_backend must declare the Hugging Face preparation contract")
    if backend.get("provider") != "huggingface-dataset":
        raise IntegrityError("preparation backend must use huggingface-dataset")
    if backend.get("path") != registry_path.as_posix():
        raise IntegrityError("preparation backend path must match manifest source_registry")
    if backend.get("manifest_binding") != "release-manifest-sha256":
        raise IntegrityError("preparation backend must bind the exact release manifest sha256")
    if backend.get("upload") != "immutable-hf-commit" or backend.get("readback") != "anonymous-hf-resolve-sha256":
        raise IntegrityError("preparation backend must upload an immutable HF commit and verify public readback")
    repository = backend.get("repository")
    if not isinstance(repository, str) or len(repository.split("/")) != 2 or any(not part for part in repository.split("/")):
        raise IntegrityError("preparation backend repository must be OWNER/REPO")
    revision = backend.get("revision")
    if not isinstance(revision, str) or not FULL_SHA.fullmatch(revision) or revision == "0" * 40:
        raise IntegrityError("preparation backend revision must be a full nonzero immutable commit SHA")
    return backend


def preparation_mirror(policy: dict[str, Any], registry_path: pathlib.Path) -> tuple[str, dict[str, Any]]:
    backend = preparation_backend(policy, registry_path)
    repository, revision, remote_path = backend["repository"], backend["revision"], backend["path"]
    return huggingface_url(repository, revision, remote_path), {
        "provider": "huggingface-dataset",
        "repository": repository,
        "revision": revision,
        "path": remote_path,
    }


def parse_lfs_pointer(pointer: bytes) -> tuple[str, int]:
    try:
        lines = pointer.decode("ascii").splitlines()
    except UnicodeDecodeError as exc:
        raise IntegrityError("candidate Git blob is not a pointer") from exc
    if len(lines) != 3 or lines[0] not in SUPPORTED_POINTER_VERSIONS:
        raise IntegrityError("candidate Git blob is not a supported pointer")
    oid_value = lines[1].removeprefix("oid ")
    if lines[1] != f"oid {oid_value}" or not oid_value.startswith("sha256:"):
        raise IntegrityError("candidate pointer has no sha256 OID")
    oid = oid_value.removeprefix("sha256:")
    if len(oid) != 64 or any(char not in "0123456789abcdef" for char in oid):
        raise IntegrityError("candidate pointer OID is invalid")
    if not lines[2].startswith("size "):
        raise IntegrityError("candidate pointer size is missing")
    try:
        size = int(lines[2].removeprefix("size "))
    except ValueError as exc:
        raise IntegrityError("candidate pointer size is invalid") from exc
    if size <= 0:
        raise IntegrityError("candidate pointer size must be positive")
    return oid, size


def run_git(arguments: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *arguments], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)


def git_output(arguments: list[str], cwd: pathlib.Path, *, availability: bool = False) -> bytes:
    result = run_git(arguments, cwd)
    if result.returncode != 0:
        error = AvailabilityError if availability else IntegrityError
        action = "remote Git operation" if availability else "git command"
        raise error(f"{action} failed (exit {result.returncode}); command output was captured and omitted")
    return result.stdout


def tracked_policy_binding(policy_path: pathlib.Path, repository_root: pathlib.Path, commit: str) -> dict[str, Any]:
    root = repository_root.resolve()
    path = policy_path.resolve()
    if policy_path.is_symlink() or not path.is_file() or not path.is_relative_to(root):
        raise IntegrityError("distribution policy must be a tracked regular file inside the candidate repository")
    relative_path = path.relative_to(root).as_posix()
    working_bytes = path.read_bytes()
    committed_bytes = git_output(["show", f"{commit}:{relative_path}"], root)
    if committed_bytes != working_bytes:
        raise IntegrityError("working distribution policy bytes do not match the exact candidate commit")
    return {
        "policy_path": relative_path,
        "policy_bytes": len(committed_bytes),
        "policy_sha256": hashlib.sha256(committed_bytes).hexdigest(),
    }


def repository_from_remote(remote_url: str) -> str:
    if ":" in remote_url and "@" in remote_url.split(":", 1)[0] and not remote_url.startswith(("ssh://", "https://", "http://")):
        host, path = remote_url.split(":", 1)
        host = host.rsplit("@", 1)[-1]
    else:
        parsed = urllib.parse.urlparse(remote_url)
        host, path = parsed.hostname or "", parsed.path.lstrip("/")
    if host.lower() != "github.com":
        raise IntegrityError("Git preparation remote must be hosted on github.com")
    repository = path.removesuffix(".git").strip("/")
    if len(repository.split("/")) != 2 or any(not part for part in repository.split("/")):
        raise IntegrityError("Git preparation remote URL does not identify OWNER/REPO")
    return repository


def download(url: str, destination: pathlib.Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "datapan-registry-materializer/1"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response, destination.open("wb") as output:
            shutil.copyfileobj(response, output, length=1024 * 1024)
    except (OSError, urllib.error.URLError) as exc:
        raise AvailabilityError(f"public registry mirror unavailable: {exc}") from exc


def validate_existing(destination: pathlib.Path, expected_bytes: int, expected_sha256: str) -> dict[str, Any] | None:
    if not destination.exists():
        return None
    try:
        validate(destination, expected_bytes, expected_sha256)
    except IntegrityError:
        raw = destination.read_bytes() if destination.is_file() else b""
        if any(raw.startswith(prefix) for prefix in SUPPORTED_POINTER_PREFIXES):
            oid, size = parse_lfs_pointer(raw)
            if (oid, size) != (expected_sha256, expected_bytes):
                raise IntegrityError("committed registry pointer does not match the exact release manifest artifact")
        return None
    return {"status": "reused", "source": "working_tree", "path": str(destination), "sha256": expected_sha256}


def selected_mirror(policy: dict[str, Any], registry_path: pathlib.Path, digest: str) -> tuple[str, dict[str, Any]]:
    """Validate the immutable canonical pin, then prefer the active preparation backend."""
    canonical = canonical_mirror(policy, registry_path, digest)
    if "preparation_backend" not in policy:
        return canonical
    return preparation_mirror(policy, registry_path)


def materialize(
    policy_path: pathlib.Path,
    manifest_path: pathlib.Path,
    output: pathlib.Path | None,
    *,
    backend: str = "auto",
) -> dict[str, Any]:
    if backend not in {"auto", "huggingface"}:
        raise IntegrityError(f"unsupported materialization backend: {backend}")
    manifest, policy = load_object(manifest_path), load_object(policy_path)
    registry_path, expected_bytes, expected_sha256 = registry_identity(manifest)
    url, identity = selected_mirror(policy, registry_path, expected_sha256)
    destination = output or registry_path
    reused = validate_existing(destination, expected_bytes, expected_sha256)
    if reused is not None:
        return reused
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=f".{destination.name}.", delete=False) as handle:
        temporary = pathlib.Path(handle.name)
    try:
        download(url, temporary)
        validate(temporary, expected_bytes, expected_sha256)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return {
        "status": "materialized",
        "source": "huggingface",
        "backend": identity["provider"],
        "provider": identity["provider"],
        "repository": identity["repository"],
        "revision": identity["revision"],
        "path": str(destination),
        "bytes": expected_bytes,
        "sha256": expected_sha256,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", type=pathlib.Path, default=pathlib.Path("policy/registry-distribution.json"))
    parser.add_argument("--manifest", type=pathlib.Path, default=pathlib.Path("manifest.json"))
    parser.add_argument("--output", type=pathlib.Path)
    parser.add_argument("--backend", choices=("auto", "huggingface"), default="auto")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        manifest, policy = load_object(args.manifest), load_object(args.policy)
        registry_path, size, digest = registry_identity(manifest)
        if args.check:
            selected_mirror(policy, registry_path, digest)
            validate(args.output or registry_path, size, digest)
            result = {"status": "verified", "path": str(args.output or registry_path), "sha256": digest}
        else:
            result = materialize(args.policy, args.manifest, args.output, backend=args.backend)
    except AvailabilityError as exc:
        print(json.dumps({"status": "availability_error", "error": str(exc)}), file=sys.stderr)
        return AVAILABILITY_EXIT
    except IntegrityError as exc:
        print(json.dumps({"status": "integrity_error", "error": str(exc)}), file=sys.stderr)
        return INTEGRITY_EXIT
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
