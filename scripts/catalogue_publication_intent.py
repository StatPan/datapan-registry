"""Create-only publication intent on the trusted registry origin.

The intent records authorization to *attempt*, not proof of publication. The
caller owns the pre-cutover fence, authenticated publication/ACK recovery and
any audited repair. No ref is renewed, updated or removed here.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess


INTENT_PREFIX = "refs/heads/automation/catalogue-publication-intent/"
MAIN = "refs/heads/main"
RECORD = "publication-intent.json"
SCHEMA = "datapan.catalogue-publication-intent.v1"
SHA = re.compile(rb"[0-9a-f]{40}")
DIGEST = re.compile(rb"[0-9a-f]{64}")
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
BOT_ID = f"{BOT_NAME} <{BOT_EMAIL}>".encode()
LOG = logging.getLogger(__name__)


class PublicationIntentError(RuntimeError):
    """The intent or transport could not be authenticated; do not dispatch."""


def _git(root: Path, *args: str, data: bytes | None = None, write_commit: bool = False,
         allow_failure: bool = False) -> subprocess.CompletedProcess[bytes]:
    # Neither replace refs nor legacy local grafts may rewrite first-parent
    # history. --no-replace-objects does not disable .git/info/grafts.
    env = {**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", "GIT_GRAFT_FILE": os.devnull}
    if write_commit:
        env.update(GIT_AUTHOR_NAME=BOT_NAME, GIT_AUTHOR_EMAIL=BOT_EMAIL,
                   GIT_COMMITTER_NAME=BOT_NAME, GIT_COMMITTER_EMAIL=BOT_EMAIL)
    try:
        result = subprocess.run(["git", "--no-replace-objects", *args], cwd=root, env=env,
                                input=data, capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PublicationIntentError(f"catalogue_publication_intent_git_{args[0]}_uncertain") from exc
    if result.returncode and not allow_failure:
        raise PublicationIntentError(f"catalogue_publication_intent_git_{args[0]}_failed")
    return result


def _oid(output: bytes) -> str:
    if not SHA.fullmatch(output.rstrip(b"\n")):
        raise PublicationIntentError("catalogue_publication_intent_invalid_object_id")
    return output.rstrip(b"\n").decode("ascii")


def _observe(root: Path, ref: str, controller: str) -> str | None:
    rows: dict[bytes, str] = {}
    result = _git(root, "ls-remote", "--refs", "origin", MAIN, ref).stdout
    for row in result.splitlines():
        oid, sep, name = row.partition(b"\t")
        if not sep or name not in (MAIN.encode(), ref.encode()) or name in rows:
            raise PublicationIntentError("catalogue_publication_intent_invalid_remote_refs")
        rows[name] = _oid(oid)
    if rows.get(MAIN.encode()) != controller:
        raise PublicationIntentError("catalogue_publication_intent_main_moved")
    return rows.get(ref.encode())


def _validate_source(root: Path, source: str, manifest: str, controller: str) -> list[bytes]:
    history = _git(root, "rev-list", "--first-parent", controller).stdout.splitlines()
    if not history or history[0] != controller.encode() or source.encode() not in history:
        raise PublicationIntentError("catalogue_publication_intent_source_not_first_parent")
    raw = _git(root, "cat-file", "commit", source).stdout
    message = raw.partition(b"\n\n")[2].splitlines()
    manifest_lines = [line for line in message if line.startswith(b"Catalogue-manifest:")]
    observations = [line for line in message if line.startswith(b"Catalogue-observation:")]
    manifest_bytes = _git(root, "cat-file", "blob", f"{source}:manifest.json").stdout
    if (manifest_lines != [b"Catalogue-manifest: " + manifest.encode()]
            or len(observations) != 1
            or not re.fullmatch(rb"Catalogue-observation: [0-9a-f]{64}", observations[0])
            or hashlib.sha256(manifest_bytes).hexdigest() != manifest):
        raise PublicationIntentError("catalogue_publication_intent_source_manifest_mismatch")
    return history[:history.index(source.encode()) + 1]


def _record(source: str, manifest: str, controller: str, nonce: str) -> bytes:
    return (json.dumps({"schema_version": SCHEMA, "source_sha": source, "manifest_sha256": manifest,
                        "controller_sha": controller, "nonce": nonce}, sort_keys=True) + "\n").encode()


def _create(root: Path, source: str, manifest: str, controller: str) -> str:
    blob = _oid(_git(root, "hash-object", "-w", "--stdin",
                     data=_record(source, manifest, controller, secrets.token_hex(32))).stdout)
    tree = _oid(_git(root, "mktree", data=f"100644 blob {blob}\t{RECORD}\n".encode()).stdout)
    return _oid(_git(root, "commit-tree", "--no-gpg-sign", tree, "-p", controller,
                     "-m", "Reserve one catalogue publication attempt [skip ci]", write_commit=True).stdout)


def _existing(root: Path, ref: str, oid: str, source: str, manifest: str,
              controller: str, history: list[bytes]) -> bool:
    # Fetch from the trusted namespace without touching the worktree, tracking
    # refs, FETCH_HEAD or tags. Authenticate the exact advertised commit, then
    # ensure the ref still points to it. Bot metadata is a format constraint,
    # not a signature; origin's existing write-authority is the trust boundary.
    _git(root, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
         "--refmap=", "origin", ref)
    if _git(root, "cat-file", "-t", oid).stdout != b"commit\n":
        raise PublicationIntentError("catalogue_publication_intent_invalid_commit_type")
    headers = _git(root, "cat-file", "commit", oid).stdout.partition(b"\n\n")[0].splitlines()
    parents = [line.removeprefix(b"parent ") for line in headers if line.startswith(b"parent ")]
    if len(parents) != 1 or parents[0] not in history or any(
        sum(line.startswith(field + b" " + BOT_ID + b" ") for line in headers) != 1
        for field in (b"author", b"committer")
    ):
        raise PublicationIntentError("catalogue_publication_intent_invalid_commit_binding")
    parent = parents[0].decode("ascii")
    tree = _git(root, "ls-tree", "-z", oid).stdout
    if not re.fullmatch(rb"100644 blob [0-9a-f]{40}\t" + re.escape(RECORD.encode()) + rb"\x00", tree):
        raise PublicationIntentError("catalogue_publication_intent_invalid_tree")
    blob = tree.split(b" ", 2)[2].split(b"\t", 1)[0].decode("ascii")
    size = _git(root, "cat-file", "-s", blob).stdout
    if not size.strip().isdigit() or int(size) > 1024:
        raise PublicationIntentError("catalogue_publication_intent_invalid_receipt_size")
    raw = _git(root, "cat-file", "blob", blob).stdout
    # Match the exact canonical envelope. This rejects extra/duplicate keys,
    # type coercions and non-canonical serialization without a lenient decoder.
    nonce = re.search(rb'"nonce": "([0-9a-f]{64})"', raw)
    if nonce is None or raw != _record(source, manifest, parent, nonce[1].decode("ascii")):
        raise PublicationIntentError("catalogue_publication_intent_receipt_mismatch")
    if _observe(root, ref, controller) != oid:
        raise PublicationIntentError("catalogue_publication_intent_ref_moved")
    if parent != controller:
        LOG.warning("catalogue_publication_intent_stale source=%s reserved_controller=%s current_controller=%s; "
                    "no redispatch without authenticated recovery or audited repair", source, parent, controller)
    return False


def reserve_catalogue_publication(root: Path, source: str, manifest_sha256: str, controller: str) -> bool:
    """True only for the confirmed CAS creator, False for a bound prior intent.

    Both SHAs are exact first-parent commits and controller must be current
    origin/main. A moved main or lost push reply can leave the ref committed;
    neither grants permission. On replay the caller must authenticate matching
    landed/ACK proof to report done. An unresolved prior intent (including a
    stale intent after main advances) is not permission for another POST.
    """
    for value, pattern in ((source, SHA), (manifest_sha256, DIGEST), (controller, SHA)):
        if not isinstance(value, str) or not value.isascii() or not pattern.fullmatch(value.encode()):
            raise PublicationIntentError("catalogue_publication_intent_invalid_input")
    fetch_urls = _git(root, "remote", "get-url", "--all", "origin").stdout.splitlines()
    push_urls = _git(root, "remote", "get-url", "--push", "--all", "origin").stdout.splitlines()
    if len(fetch_urls) != 1 or not fetch_urls[0] or fetch_urls != push_urls:
        raise PublicationIntentError("catalogue_publication_intent_origin_disagrees")

    ref = INTENT_PREFIX + source
    prior = _observe(root, ref, controller)
    history = _validate_source(root, source, manifest_sha256, controller)
    if prior is not None:
        return _existing(root, ref, prior, source, manifest_sha256, controller, history)

    candidate = _create(root, source, manifest_sha256, controller)
    prior = _observe(root, ref, controller)
    if prior is not None:
        return _existing(root, ref, prior, source, manifest_sha256, controller, history)

    # Only the intent ref is in the write set. A no-op main refspec would not
    # compare main on the server. Recheck main after the write and fail closed
    # on observed movement, leaving any successful reservation in place.
    result = _git(root, "push", "--porcelain", "--no-follow-tags", "--no-recurse-submodules",
                  f"--force-with-lease={ref}:", "origin", f"{candidate}:{ref}", allow_failure=True)
    statuses = [line for line in result.stdout.splitlines() if b"\t" in line]
    binding = f"{candidate}:{ref}".encode()
    if result.returncode == 0 and statuses == [b"*\t" + binding + b"\t[new branch]"]:
        if _observe(root, ref, controller) != candidate:
            raise PublicationIntentError("catalogue_publication_intent_ref_moved")
        return True

    rejected = [b"!\t" + binding + b"\t" + reason for reason in (
        b"[rejected] (stale info)", b"[remote rejected] (failed to update ref)",
    )]
    if result.returncode == 1 and len(statuses) == 1 and statuses[0] in rejected:
        prior = _observe(root, ref, controller)
        if prior is not None and prior != candidate:
            return _existing(root, ref, prior, source, manifest_sha256, controller, history)
    raise PublicationIntentError("catalogue_publication_intent_cas_uncertain")
