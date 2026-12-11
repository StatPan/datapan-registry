"""Expiry checks shared by catalogue selection and generation retention."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Mapping
from typing import Any


def parse_expiry(value: Any) -> dt.datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        value,
    ):
        raise ValueError("invalid_expiry_timestamp")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(dt.timezone.utc)
        fraction = re.search(r"\.([0-9]+)", value)
        # datetime truncates after six places; round the cutoff up so that
        # truncation cannot make evidence appear expired a microsecond early.
        if fraction and any(digit != "0" for digit in fraction[1][6:]):
            parsed += dt.timedelta(microseconds=1)
        return parsed
    except (OverflowError, ValueError) as exc:
        raise ValueError("invalid_expiry_timestamp") from exc


def checkpoint_artifacts_and_lease_expired(
    checkpoint: Mapping[str, Any], evaluation_now: dt.datetime,
) -> bool:
    """Require positive expiry evidence; validate it even if one locator is live."""
    expiries = []
    lease = checkpoint.get("lease")
    if lease is not None:
        if not isinstance(lease, Mapping):
            raise ValueError("invalid_checkpoint_lease")
        expiries.append(parse_expiry(lease.get("expires_at")))
    inputs = checkpoint.get("input_artifacts")
    if not isinstance(inputs, list) or not inputs:
        raise ValueError("missing_checkpoint_input_artifacts")
    for artifact in inputs:
        if not isinstance(artifact, Mapping):
            raise ValueError("invalid_checkpoint_input_artifact")
        expiries.append(parse_expiry(artifact.get("expires_at")))
    output = checkpoint.get("output_artifact")
    if output is not None:
        if not isinstance(output, Mapping) or "artifact_id" not in output:
            raise ValueError("invalid_checkpoint_output_artifact")
        expiry = parse_expiry(output.get("expires_at"))
        artifact_id = output["artifact_id"]
        if artifact_id is not None:
            if not isinstance(artifact_id, str) or not artifact_id.strip():
                raise ValueError("invalid_checkpoint_output_artifact_id")
            expiries.append(expiry)
    return max(expiries) <= evaluation_now
