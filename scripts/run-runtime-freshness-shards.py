#!/usr/bin/env python3
"""Staging-only freshness supervisor; no released CLI adapter or entry point."""

from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from enum import Enum, auto
from pathlib import Path
from typing import NamedTuple, Protocol

import jsonschema

from replay_workspace import _defer_interruptions, _interruptible


SHARDS = 8
JOB_SECONDS = 3600
SETUP_MARGIN_SECONDS = 300
CLEANUP_SECONDS = 2
SPACING_SECONDS = 1
PLAN_SECONDS = 120
VERIFY_SECONDS = 600
MERGE_SECONDS = 120
RECEIPT_SECONDS = 120
MAX_PACKET_BYTES = 16 * 1024 * 1024
REGISTRY_SOURCE = Path("data/data-go-kr.registry.json")
OPERATION_MANIFEST = Path("reports/data-go-kr/operation-manifest.json")
THROTTLE_CODES = {"22", "23", "429"}
STATUSES = {"verified", "failed", "skipped", "unknown"}
# Stable Registry catalog-report fields are not a throttle wire. Reject raw
# request data rather than copying it into staged evidence.
UNSAFE_FIELDS = {
    "url", "request_url", "request_urls", "response_body", "response_bodies", "body",
    "credential_value", "credential_hash", "authorization", "authorization_header",
    "servicekey", "service_key", "apikey", "api_key", "secret", "token", "params",
    "headers", "request_headers", "response_headers", "request_values", "response_values",
    "raw_request", "raw_response", "auth_message", "error_message", "message",
}
UNSAFE_TEXT = re.compile(r"https?://|\bbearer\s+|(?:service[_-]?key|api[_-]?key|secret|token)\s*=", re.I)


class StopReason(Enum):
    NONE = auto()
    HTTP_429 = auto()
    PROVIDER_22 = auto()
    RATE_LIMITED = auto()


class ThrottleEvidence(NamedTuple):
    """In-memory classifications, not the CLI's serialization contract."""

    stop: StopReason
    retry_after_present: bool
    requests_by_host: Mapping[str, int]
    minimum_spacing_seconds: float


class Verifier(Protocol):
    def command(self, registry: Path, report: Path, scratch: Path, batch_size: int, timeout: str) -> Sequence[str]:
        """Build argv only; run no process and put no credential in argv."""

    def inspect(self, report: Path, scratch: Path, exit_code: int) -> ThrottleEvidence:
        """Decode bounded release-specific evidence; reject missing/ambiguous metadata.

        A stop may be returned even if the report is absent or partial. To
        continue, leave a safe, complete catalog report at `report`.
        """


class GuardStop(RuntimeError):
    """Only fixed supervisor diagnostics may leave the staging boundary."""


class Budget:
    def __init__(self, job_started: float) -> None:
        now = time.monotonic()
        if not math.isfinite(job_started) or job_started > now:
            raise GuardStop("invalid monotonic job start")
        self.deadline = min(job_started + JOB_SECONDS, now + JOB_SECONDS - SETUP_MARGIN_SECONDS)

    def remaining(self, deadline: float) -> float:
        seconds = min(self.deadline, deadline) - time.monotonic()
        if seconds <= 0:
            raise GuardStop("freshness deadline exceeded")
        return seconds

    def step(self, cap: float) -> float:
        deadline = min(self.deadline - CLEANUP_SECONDS, time.monotonic() + cap)
        self.remaining(deadline)
        return deadline

    def cool_down(self, cli_completed: float) -> None:
        next_cli = cli_completed + SPACING_SECONDS
        if next_cli >= self.deadline - CLEANUP_SECONDS:
            raise GuardStop("insufficient time for shard cooldown")
        while (wait := next_cli - time.monotonic()) > 0:
            time.sleep(wait)
        self.remaining(self.deadline - CLEANUP_SECONDS)


def run_step(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], budget: Budget, deadline: float) -> int:
    """Own and kill the subprocess group before reaping its leader, even on success."""
    with ExitStack() as cleanup:
        def stop(child: subprocess.Popen) -> None:
            with _defer_interruptions():
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=CLEANUP_SECONDS)

        with _defer_interruptions():
            budget.remaining(deadline)
            child = subprocess.Popen(
                argv, cwd=cwd, env=env, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            cleanup.callback(stop, child)
        while True:
            remaining = budget.remaining(deadline)
            # WNOWAIT keeps ownership of the PID/PGID until group cleanup.
            completed = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if completed is not None:
                budget.remaining(deadline)
                if completed.si_code != os.CLD_EXITED:
                    raise GuardStop("freshness subprocess terminated by signal")
                return completed.si_status
            time.sleep(min(0.05, remaining))


def reject_constant(_value: str) -> None:
    raise GuardStop("malformed JSON packet")


def unique_object(items: list[tuple]) -> dict:
    result: dict = {}
    for key, value in items:
        if key in result:
            raise GuardStop("ambiguous JSON packet")
        result[key] = value
    return result


def load_packet(path: Path, max_bytes: int = MAX_PACKET_BYTES) -> dict:
    # No stale or indirect packet reads (including symlinks/FIFOs).
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        metadata = os.fstat(file.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > max_bytes:
            raise GuardStop("invalid packet file")
        data = file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise GuardStop("oversized packet file")
    packet = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant)
    if not isinstance(packet, dict):
        raise GuardStop("malformed JSON packet")
    return packet


def check_safe(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key.casefold() in UNSAFE_FIELDS or UNSAFE_TEXT.search(key):
                raise GuardStop("unsafe evidence field")
            check_safe(item)
    elif isinstance(value, list):
        for item in value:
            check_safe(item)
    elif isinstance(value, str) and UNSAFE_TEXT.search(value):
        raise GuardStop("unsafe evidence value")
    elif isinstance(value, float) and not math.isfinite(value):
        raise GuardStop("malformed JSON packet")


def check_throttle(evidence: ThrottleEvidence) -> None:
    if isinstance(evidence, ThrottleEvidence) and (
        evidence.stop in (StopReason.HTTP_429, StopReason.PROVIDER_22, StopReason.RATE_LIMITED)
        or evidence.retry_after_present is True
    ):
        raise GuardStop("provider throttle: entire freshness run stopped")
    if (
        not isinstance(evidence, ThrottleEvidence) or evidence.stop is not StopReason.NONE
        or evidence.retry_after_present is not False or not isinstance(evidence.requests_by_host, Mapping)
        or any(type(host) is not str or not host or type(count) is not int or count < 0
               for host, count in evidence.requests_by_host.items())
        or type(evidence.minimum_spacing_seconds) not in {int, float}
        or not math.isfinite(evidence.minimum_spacing_seconds)
        or evidence.minimum_spacing_seconds < SPACING_SECONDS
    ):
        raise GuardStop("missing or invalid throttle evidence")


def row_key(row: dict) -> tuple[str, str]:
    pair = row.get("dataset_id"), row.get("operation")
    if not all(type(part) is str and part for part in pair):
        raise GuardStop("invalid operation identity")
    return pair


def digest_file(path: Path, budget: Budget, deadline: float) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            budget.remaining(deadline)
            digest.update(block)
    return digest.hexdigest()


def plan_members(plan: dict, *, shard: int, seed: int, size: int, snapshot: dict) -> dict:
    if plan["registry_snapshot"] != snapshot:
        raise GuardStop("shard plan does not match trusted registry snapshot")
    selection = plan["selection"]  # batch schema was checked first
    operations = plan["operations"]
    if any(selection[key] != value for key, value in {
        "shard_index": shard, "shard_count": SHARDS, "rotation_seed": seed, "batch_size": size,
        "selected_operations": size,
    }.items()) or len(operations) != size:
        raise GuardStop("plan does not match shard selection")
    for row in operations:
        binding = row.get("contract_binding")
        if binding is not None and (
            binding["source_snapshot_sha256"] != snapshot["source_sha256"]
            or binding["operation_manifest_sha256"] != snapshot["operation_manifest_sha256"]
            or binding["identity_key"] != row["identity_key"]
            or binding["dataset_id"] != row["dataset_id"]
            or binding["source_id"] != "data_go_kr"
        ):
            raise GuardStop("shard operation binding does not match trusted plan")
    members = {row_key(row): row["identity_key"] for row in operations}
    if len(members) != size or len(set(members.values())) != size:
        raise GuardStop("ambiguous plan members")
    return members


def is_throttle_code(value: object) -> bool:
    return type(value) in (int, str) and str(value).strip() in THROTTLE_CODES


def stop_on_observed_throttle(report: dict) -> None:
    results = report.get("results")
    for row in results if isinstance(results, list) else ():
        if not isinstance(row, dict):
            continue
        provider = row.get("provider_status")
        if row.get("http_status") in (429, "429") or (
            isinstance(provider, dict) and any(is_throttle_code(provider.get(field)) for field in ("code", "reason_code"))
        ):
            raise GuardStop("provider throttle: entire freshness run stopped")


def report_members(report: dict, planned: dict, *, limit: int) -> dict:
    stop_on_observed_throttle(report)
    results = report.get("results")
    if not isinstance(results, list):
        raise GuardStop("missing verification results")
    statuses = dict.fromkeys(STATUSES, 0)
    members: dict = {}
    for row in results:
        if not isinstance(row, dict):
            raise GuardStop("malformed verification member")
        provider_status = row.get("provider_status")
        http_status = row.get("http_status")
        if (http_status is not None and (type(http_status) is not int or not 100 <= http_status <= 599)
                or provider_status is not None and not isinstance(provider_status, dict)):
            raise GuardStop("malformed verification outcome metadata")
        if isinstance(provider_status, dict) and any(
            type(provider_status[field]) not in (str, int)
            for field in ("code", "reason_code") if field in provider_status
        ):
            raise GuardStop("malformed provider code")
        key = row_key(row)
        status = row.get("status")
        if (key not in planned or key in members or row.get("identity_key", planned[key]) != planned[key]
                or row.get("contract_binding") is not None or type(status) is not str or status not in statuses):
            raise GuardStop("invalid or ambiguous verification member")
        members[key] = row
        statuses[status] += 1
    if (members.keys() != planned.keys() or report.get("provider") != "data.go.kr"
            or type(report.get("limit")) is not int or report["limit"] != limit
            or report.get("truncated") is not False or type(report.get("filtered_count")) is not int
            or report["filtered_count"] != len(members)):
        raise GuardStop("verification coverage does not match plan")
    summary = report.get("summary")
    if (not isinstance(summary, dict) or any(type(count) is not int for count in summary.values())
            or summary != {"total": len(members), **statuses}):
        raise GuardStop("verification summary does not match results")
    check_safe(report)
    return members


class Publication:
    """Track only this run's directory across cleanup, cancellation and timeout."""

    def __init__(self, output: Path) -> None:
        self.output = output
        self.identity: tuple[int, int] | None = None

    def promote(self, candidate: Path) -> None:
        # GNU/Linux renameat2 gives an atomic no-replace operation. Path.rename
        # can silently replace an empty directory created after a preflight.
        rename = ctypes.CDLL(None).renameat2
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        rename.restype = ctypes.c_int
        info = candidate.stat()
        self.identity = (info.st_dev, info.st_ino)
        at_fdcwd, rename_noreplace = -100, 1
        if rename(at_fdcwd, os.fsencode(candidate), at_fdcwd, os.fsencode(self.output), rename_noreplace):
            raise GuardStop("could not admit completed freshness output")

    def rollback(self) -> None:
        if self.identity is not None:
            try:
                info = self.output.lstat()
            except FileNotFoundError:
                return
            if (info.st_dev, info.st_ino) == self.identity:
                shutil.rmtree(self.output)


def run_shards(*, root: Path, output: Path, verifier: Verifier, merge_binary: Path,
               rotation_seed: int, batch_size: int, timeout: str, run_id: str,
               job_started: float, verify_env: Mapping[str, str]) -> None:
    """Stage exactly eight triples and the existing receipt, or publish nothing.

    Only a future release-bound caller may supply the verifier. There is no
    executable/default adapter, version override, or old-CLI fallback.
    """
    budget = Budget(job_started)
    publication = Publication(output.absolute())
    try:
        try:
            with _interruptible():
                try:
                    _run_shards(root.resolve(), publication, verifier, merge_binary,
                                rotation_seed, batch_size, timeout, run_id, verify_env, budget)
                    budget.remaining(budget.deadline)
                except BaseException:
                    # Keep signal handling installed until owned output is gone.
                    with _defer_interruptions():
                        publication.rollback()
                    raise
        except BaseException:
            # Also cover an interruption while leaving the signal context.
            publication.rollback()
            raise
    except GuardStop:
        raise
    except Exception:
        # subprocess errors, parser exceptions and adapter errors can contain
        # paths, wire values or argv. Never display them or chain the exception.
        raise GuardStop("freshness step failed or produced invalid evidence") from None


def _run_shards(root: Path, publication: Publication, verifier: Verifier, merge_binary: Path, rotation_seed: int,
                batch_size: int, timeout: str, run_id: str, verify_env: Mapping[str, str], budget: Budget) -> None:
    if (not verifier or not merge_binary.is_absolute() or rotation_seed < 0 or batch_size < 1
            or not re.fullmatch(r"[0-9]+", run_id) or not re.fullmatch(r"[1-9][0-9]*(?:ms|s|m)", timeout)):
        raise GuardStop("invalid staging inputs")
    output = publication.output
    if os.path.lexists(output):
        raise GuardStop("staging output already exists")
    pin_deadline = budget.step(PLAN_SECONDS)
    snapshot = {
        "source_sha256": digest_file(root / REGISTRY_SOURCE, budget, pin_deadline),
        "operation_manifest_sha256": digest_file(root / OPERATION_MANIFEST, budget, pin_deadline),
    }
    schema = load_packet(root / "schemas/datapan.runtime-freshness-batch.v1.schema.json")
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    with tempfile.TemporaryDirectory(prefix=".freshness-private-", dir=output.parent) as work:
        scratch = Path(work)
        candidate = scratch / "complete"
        candidate.mkdir()
        planned: dict = {}
        identities: set[str] = set()
        reported: dict = {}
        inputs: list[str] = []
        completed = None
        for shard in range(SHARDS):
            shard_inputs = scratch / f"work-{shard}"
            shard_inputs.mkdir()
            packet = candidate / f"shard-{shard}"
            packet.mkdir()
            registry = shard_inputs / "registry.json"
            plan_path = packet / "batch-plan.json"
            report = shard_inputs / "verification.json"
            plan_deadline = budget.step(PLAN_SECONDS)
            code = run_step([
                sys.executable, str(root / "scripts/generate-runtime-freshness-batch.py"),
                "--rotation-seed", str(rotation_seed), "--shard-index", str(shard), "--shard-count", str(SHARDS),
                "--batch-size", str(batch_size), "--output-registry", str(registry), "--output-plan", str(plan_path),
            ], cwd=root, env={}, budget=budget, deadline=plan_deadline)
            if code or not registry.is_file() or registry.is_symlink():
                raise GuardStop("shard batch generation failed")
            plan = load_packet(plan_path)
            if not validator.is_valid(plan):
                raise GuardStop("invalid batch plan schema")
            check_safe(plan)
            members = plan_members(plan, shard=shard, seed=rotation_seed, size=batch_size, snapshot=snapshot)
            if planned.keys() & members.keys() or identities.intersection(members.values()):
                raise GuardStop("overlapping shard plans")
            planned.update(members)
            identities.update(members.values())
            budget.remaining(plan_deadline)
            if completed is not None:
                budget.cool_down(completed)
            verify_deadline = budget.step(VERIFY_SECONDS)
            try:
                argv = verifier.command(registry, report, shard_inputs, batch_size, timeout)
            except Exception:
                raise GuardStop("verification adapter could not build command") from None
            code = run_step(argv, cwd=root, env=verify_env, budget=budget, deadline=verify_deadline)
            completed = time.monotonic()  # after the CLI exits and group cleanup returns
            try:
                raw_report = load_packet(report)
            except (OSError, ValueError, GuardStop):
                raw_report = None
            if raw_report is not None:
                stop_on_observed_throttle(raw_report)
            try:
                evidence = verifier.inspect(report, shard_inputs, code)
            except Exception:
                raise GuardStop("verification adapter could not read throttle evidence") from None
            check_throttle(evidence)
            if raw_report is None:
                raise GuardStop("missing or malformed raw verification report")
            verification = load_packet(report)
            reported.update(report_members(verification, members, limit=batch_size))
            # Preserve the current stable verify exit semantics, not a guessed
            # new throttle exit code. Auth-missing is still an observed exit.
            if code not in (0, 3, 4) or (code != 3 and (code == 4) != bool(verification["summary"]["failed"])):
                raise GuardStop("inconsistent verification exit status")
            staged_report = packet / "verification.json"
            report.rename(staged_report)
            (packet / "exit-code.txt").write_text(f"{code}\n", encoding="ascii")
            inputs.extend(("--input", str(staged_report)))
            budget.remaining(verify_deadline)

        raw_combined = scratch / "merged.json"
        merge_deadline = budget.step(MERGE_SECONDS)
        if run_step([str(merge_binary), "catalog", "verify", "merge", *inputs,
                     "--output", str(raw_combined), "--json"], cwd=root, env={}, budget=budget, deadline=merge_deadline):
            raise GuardStop("shard merge failed")
        merged = load_packet(raw_combined, SHARDS * MAX_PACKET_BYTES)
        if report_members(merged, planned, limit=SHARDS * batch_size) != reported:
            raise GuardStop("merge changed shard results")
        budget.remaining(merge_deadline)

        consolidated = candidate / "consolidated"
        receipt_deadline = budget.step(RECEIPT_SECONDS)
        if run_step([sys.executable, str(root / "scripts/consolidate-runtime-freshness-run.py"),
                     "--root", str(candidate), "--combined", str(raw_combined),
                     "--sanitized-output", str(consolidated / "verification.json"),
                     "--expected-shards", str(SHARDS), "--run-id", run_id,
                     "--output", str(consolidated / "run-receipt.json")],
                    cwd=root, env={}, budget=budget, deadline=receipt_deadline):
            raise GuardStop("complete run receipting failed")
        for path in (consolidated / "run-receipt.json", consolidated / "verification.json"):
            check_safe(load_packet(path, SHARDS * MAX_PACKET_BYTES))
        budget.remaining(receipt_deadline)
        publication.promote(candidate)
        budget.remaining(receipt_deadline)


if __name__ == "__main__":
    raise SystemExit("staging only: released freshness verification adapter is not configured")
