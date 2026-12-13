"""Verification-only lineage for byte-pinned, independently re-proven runs."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
import re
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile
from zlib import error as ZipDataError


REPOSITORY = "StatPan/datapan-registry"
# This is the reviewed activation set, not a discovery mechanism. A proof file
# alone (including one placed next to a producer artifact) cannot grant trust.
PROOF_SHA256: dict[str, str] = {
    "44854364305": "b2a03608af66c99b652cf84af8db14cd9a7029db9fc737f2e22e9669edaa8299",
    "44970491970": "279f9812fd69e7aa2b4306e3f985b5f9b76092a5aaaf9cb3da77d80bed4b57f3",
    "45095673709": "4e55d34e4907ccee66ef0695c44c6cde36f5fcb56655eb02f311746233b7fb70",
    "45332249886": "262ce087e9289dc08ae9b8f0a1f6021fc1c30f73462ce9f3298b7fd2b4e2acd3",
    "45544677481": "e79d05eec9ffb39f98280c012f255559764b8081c5325af92109a685c946b6be",
    "45749387576": "0029840d0f26605dd891b2ecaf4ccc7950bad7c3a5d14679f3b0247665e00ea7",
    "45935170874": "2a2338e9577b383a5c24461be0e06bcf2f0e29346ed4d5218a985236f644b1ae",
    "46102039612": "6cf175926cbcb99dfe9388d857bf28268fc79e79f33c9d1d2c57dc03cb86438b",
    "46213805424": "2a57e4b0bb7e42b2b4c83fc87e008b02f476841d1f581df4976debbc3fff884b",
    "46342380295": "e91a68041c142e7d32ab367e4f67048af7e3ff661990f7abbf06ae3d88600fb3",
    "46621163277": "efe74e7c2e949d539549f1e308e01e73cadd44665ae0a45a2d5db977d1587966",
    "46928446077": "f238de89864f7ef42ff0538d974febd9937607049c42d6c901c629033cdace99",
    "47201665571": "7f8cb2a38d576f4af088e523ea6f214fd48c4b34e624932f578818903ecbe134",
    "47470094434": "66469153e09971346d72e61bd25680359ea4f11c39b58ac377991a139520e8d9",
    "47597524430": "385301d93b002ab9265ca8f901cf6604f7111d5f0fefc99bde3e7289eaf70ef4",
    "47735947438": "c2ac47b40602ffd08fa7d5129954f64991b10e2c7b302e2dfe6af0f774099481",
    "48007538849": "0b335d72aee7685ab5fbfa317392e604d825ad95f734c02c351e6334c6c819ad",
    "48237647008": "cfd03bba14e4fe18b429f7ab816cbc1c2b943c9acaba042b81c04711454b0e4f",
    "48515220868": "7f11794f300c2e989554e730dbee1194a8174de82ec7ccf40bb20c8036fb5f22",
    "48767908085": "c5351c9047e37f46cba7cc079ce5dd103779a56947ef70e71a21751e646e166e",
    "48966251972": "86b2ac5d22a4be77f8b3f807dbb53b86c3867cfb6977f7c49a0b8abc046a8e96",
}
PROOF_DIR = Path(__file__).resolve().parents[1] / "contracts/runtime-freshness-plan-reproof"
MEMBERS = {"verification.json": 32 * 1024 * 1024, "run-receipt.json": 1024 * 1024}
INPUT_LIMITS = {"producer.json": 1024, "meta": 128, "receipt.zip": sum(MEMBERS.values())}


def is_historical(run_id: object) -> bool:
    return isinstance(run_id, str) and run_id in PROOF_SHA256


def read_limited(path: Path, limit: int) -> bytes:
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError("historical_input_size_invalid")
    return data


def snapshot_bundle(source: Path, destination: Path) -> None:
    """Carry immutable copies from the transaction preflight to its children."""
    try:
        destination.mkdir(mode=0o700)
        for name, limit in INPUT_LIMITS.items():
            (destination / name).write_bytes(read_limited(source / name, limit))
    except OSError:
        raise ValueError("historical_producer_evidence_missing") from None


def validate_archive(
    bundle: Path, report: Path, receipt: Path, producer: dict[str, str],
    proof_identity: dict[str, Any] | None,
) -> tuple[Path, Path]:
    """At apply entry, bind externally supplied pins to the exact source bytes."""
    from catalogue_verified_promotion import GateError, member

    try:
        pin = json.loads(read_limited(bundle / "producer.json", INPUT_LIMITS["producer.json"]))
        metadata = re.fullmatch(rb"[1-9][0-9]*\tsha256:([a-f0-9]{64})\n?",
                                read_limited(bundle / "meta", INPUT_LIMITS["meta"]))
        blob = read_limited(bundle / "receipt.zip", INPUT_LIMITS["receipt.zip"])
    except (OSError, ValueError, RecursionError):
        raise ValueError("producer_archive_evidence_invalid") from None
    if not isinstance(pin, dict) or type(pin.get("id")) is not int or pin["id"] < 1:
        raise ValueError("producer_archive_identity_mismatch")
    expected = {
        "repository": REPOSITORY, "run_id": str(pin["id"]), "revision": pin.get("head_sha"),
        "run_url": f"https://github.com/{REPOSITORY}/actions/runs/{pin['id']}",
    }
    revision, attempt = pin.get("head_sha"), pin.get("run_attempt")
    if (producer != expected or not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision)
            or type(attempt) is not int or attempt < 1 or pin.get("event") not in ("schedule", "workflow_dispatch")
            or proof_identity is None or type(proof_identity.get("run_attempt")) is not int
            or proof_identity["run_attempt"] != attempt):
        raise ValueError("producer_archive_identity_mismatch")
    digest = sha256(blob).hexdigest()
    if metadata is None or metadata.group(1).decode("ascii") != digest or proof_identity.get("artifact_sha256") != digest:
        raise ValueError("producer_archive_digest_mismatch")
    try:
        with ZipFile(BytesIO(blob)) as archive:
            if sorted(archive.namelist()) != sorted(MEMBERS):
                raise ValueError("unexpected archive members")
            paths = []
            for name, original in zip(MEMBERS, (report, receipt), strict=True):
                data = member(archive, name, MEMBERS[name])
                if data != read_limited(original, MEMBERS[name]):
                    raise ValueError("changed archive member")
                target = bundle / name
                target.write_bytes(data)
                paths.append(target)
        raw_receipt = json.loads(paths[1].read_bytes())
        if not isinstance(raw_receipt, dict) or raw_receipt.get("run_id") != expected["run_id"]:
            raise ValueError("changed producer receipt identity")
    except (BadZipFile, OSError, RuntimeError, ValueError, GateError, ZipDataError):
        raise ValueError("producer_archive_members_invalid") from None
    return paths[0], paths[1]


def for_validation(
    report_path: Path, receipt_path: Path, receipt: dict[str, Any], bundle: Path | None,
) -> dict[str, Any]:
    """Return the original receipt, or a plan-only view for the strict validator."""
    run_id = receipt.get("run_id")
    if not is_historical(run_id):
        return receipt
    if bundle is None:
        raise ValueError("historical_producer_evidence_missing")

    from runtime_freshness_plan_reproof import artifact_members, load, validate_reproof

    try:
        pin = load(read_limited(bundle / "producer.json", INPUT_LIMITS["producer.json"]))
        metadata = read_limited(bundle / "meta", INPUT_LIMITS["meta"])
        blob = read_limited(bundle / "receipt.zip", 4 * 1024 * 1024)
    except (OSError, ValueError, RecursionError):
        raise ValueError("historical_producer_evidence_invalid") from None
    if not isinstance(pin, dict) or type(pin.get("id")) is not int or str(pin["id"]) != run_id:
        raise ValueError("historical_producer_identity_mismatch")
    try:
        record = read_limited(PROOF_DIR / f"{run_id}.json", 32768)
    except (OSError, ValueError):
        raise ValueError("historical_reproof_missing") from None
    try:
        report_bytes, derived_bytes = validate_reproof(
            record, trusted_record_sha256=PROOF_SHA256[run_id], trusted_pin=pin,
            artifact_metadata=metadata, artifact_zip=blob,
        )
        _, _, receipt_bytes = artifact_members(metadata, blob)
        if report_path.read_bytes() != report_bytes or receipt_path.read_bytes() != receipt_bytes:
            raise ValueError("historical_artifact_members_mismatch")
        # Independently constrain the projection to batch_plan only. Neither
        # the raw bytes nor any other parsed field is replaced downstream.
        derived = load(derived_bytes)
        refs = [shard["batch_plan"] for shard in derived["shards"]]
        projected = {**receipt, "shards": [
            {**shard, "batch_plan": ref} for shard, ref in zip(receipt["shards"], refs, strict=True)
        ]}
        if projected != derived:
            raise ValueError("historical_reproof_projection_mismatch")
    except (OSError, ValueError, KeyError, TypeError, RecursionError, ZipDataError):
        raise ValueError("historical_reproof_rejected") from None
    return projected
