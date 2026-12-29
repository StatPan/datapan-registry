"""Lossless JSON and identity admission shared by rights producers and consumers."""
import json


class AmbiguousEvidence(ValueError):
    """Invalid evidence must not count as a tolerable transport failure."""


def parse_unique_json(raw: bytes | str):
    """Reject repeated members at any depth before dict conversion loses evidence."""
    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise AmbiguousEvidence("duplicate JSON member")
        return obj

    return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw, object_pairs_hook=unique_object)


def required_id(row, field):
    key = row.get(field) if isinstance(row, dict) else None
    if not isinstance(key, str) or not key.strip() or key != key.strip():
        raise AmbiguousEvidence(f"missing or ambiguous {field}")
    return key


def unique_index(rows, field):
    result = {}
    for row in rows:
        key = required_id(row, field)
        if key in result:
            raise ValueError(f"duplicate {field}")
        result[key] = row
    return result
