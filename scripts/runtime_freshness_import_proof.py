"""Content binding for imports promoted by the exact-verify fast-forward path."""

import hashlib
import json
from pathlib import Path
import re


DIRECTORY = Path("reports/runtime-freshness-import-proofs")
SCHEMA = "datapan.runtime-freshness-import-proof.v1"


def path_for(run_id):
    if not isinstance(run_id, str) or not re.fullmatch(r"[1-9][0-9]*", run_id):
        raise ValueError("invalid freshness proof run ID")
    return DIRECTORY / f"{run_id}.json"


def proof_for(admission_bytes, receipt_bytes, *, base_sha, artifact_sha256, run_attempt):
    if not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        raise ValueError("invalid freshness proof base")
    if not isinstance(artifact_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", artifact_sha256):
        raise ValueError("invalid freshness proof artifact digest")
    if type(run_attempt) is not int or run_attempt < 1:
        raise ValueError("invalid freshness proof run attempt")
    admission = json.loads(admission_bytes)
    inputs = admission["inputs"]
    return {
        "schema_version": SCHEMA,
        "run_id": admission["run_id"],
        "producer_revision": admission["producer"]["revision"],
        "run_attempt": run_attempt,
        "base_sha": base_sha,
        "artifact_sha256": artifact_sha256,
        "admission_sha256": hashlib.sha256(admission_bytes).hexdigest(),
        "import_receipt_sha256": hashlib.sha256(receipt_bytes).hexdigest(),
        "sanitized_report_sha256": inputs["sanitized_report_sha256"],
        "run_receipt_sha256": inputs["run_receipt_sha256"],
    }


def validate(proof_bytes, admission_bytes, receipt_bytes, *, expected_base=None):
    proof = json.loads(proof_bytes)
    if not isinstance(proof, dict):
        raise ValueError("freshness proof must be an object")
    if proof != proof_for(
        admission_bytes, receipt_bytes,
        base_sha=proof.get("base_sha"), artifact_sha256=proof.get("artifact_sha256"),
        run_attempt=proof.get("run_attempt"),
    ) or (expected_base is not None and proof["base_sha"] != expected_base):
        raise ValueError("fast-forward proof does not match import content or base")
