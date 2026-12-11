#!/usr/bin/env python3
"""Rebuild one read-only candidate from a pinned base and verified detail records."""

import argparse
from collections import Counter
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import zipfile

from catalogue_shadow_detail import Budget, OutOfBudget, Unverified, fetch_detail, probe_url_allowed, reconciler
from catalogue_shadow_input import latest_observation

POLICY = "catalogue-shadow-v1"
CANONICAL = Path("data/data-go-kr.registry.json")
LIST_FIELDS = ("list_title", "desc", "org_cd", "org_nm", "updated_at", "api_type", "data_format",
               "keywords", "new_category_cd", "is_charged", "is_confirmed_for_dev_nm",
               "is_confirmed_for_prod_nm", "is_deleted", "is_list_deleted")
PUBLIC_FIELDS = {"title": "list_title", "description": "desc", "organization": "org_nm"}


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(encode(value))
    tmp.replace(path)


def rows_by_id(rows):
    if not isinstance(rows, list):
        raise ValueError("registry_not_a_list")
    result = {}
    for row in rows:
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not re.fullmatch(r"[0-9]+", key) or key in result:
            raise ValueError("invalid_or_duplicate_dataset_id")
        result[key] = row
    return result


def raw(row):
    return row.get("source", {}).get("raw", {})


def normalized(value):
    return " ".join(value.split()) if isinstance(value, str) else value


def list_view(row):
    fields = raw(row)
    return [normalized(fields.get(field)) for field in LIST_FIELDS]


def list_diff(base, observed):
    return ({key: "added" for key in observed.keys() - base.keys()}
            | {key: "changed" for key in observed.keys() & base.keys()
               if list_view(base[key]) != list_view(observed[key])}
            | {key: "possibly_removed" for key in base.keys() - observed.keys()})


def checkpoint(root, key):
    path = root / "checkpoint.json"
    if path.exists():
        old = json.loads(path.read_bytes())
        if old["key"] == key:
            return old
        path.replace(root / "previous-checkpoint.json")
    return {"key": key, "requests": 0, "attempts": {}, "details": {}}


def cached(root, refs, identity, fingerprint):
    address = refs.get(identity)
    if not isinstance(address, str) or not re.fullmatch(r"[0-9a-f]{64}", address):
        return None
    try:
        data = (root / "details" / f"{address}.json").read_bytes()
        if digest(data) == address:
            record = json.loads(data)
            if record["identity"] == identity and record["fingerprint"] == fingerprint:
                detail = record["detail"]
                if detail["kind"] in {"upstream_missing", "upstream_present"} or (
                    detail["kind"] == "rest" and detail["operations"] and all(
                        op["method"] in {"GET", "POST"} and probe_url_allowed(op["url"])
                        and probe_url_allowed(op["verified_url"]) for op in detail["operations"]
                    )
                ):
                    return detail, address
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def apply_detail(previous, observed, detail):
    if detail["kind"] != "rest" or any(raw(observed).get(k) == "Y" for k in ("is_deleted", "is_list_deleted")):
        raise Unverified("list_detail_conflict")
    if previous and any(raw(previous).get(k) == "Y" for k in ("is_deleted", "is_list_deleted")):
        raise Unverified("existing_tombstone_requires_review")
    row = deepcopy(previous or observed)
    field_updates = {key: raw(observed)[key] for key in LIST_FIELDS if raw(observed).get(key) not in (None, "")}
    for key, source_key in PUBLIC_FIELDS.items():
        if source_key in field_updates and (not row.get(key) or row.get(key) == raw(row).get(source_key)):
            row[key] = field_updates[source_key]
    raw(row).update(field_updates)

    def match(op):
        url = raw(op).get("operation_url") or op.get("endpoint") or ""
        method = str(op.get("method") or "").upper()
        matches = [item for item in detail["operations"] if
                   (not method or method == item["method"]) and
                   any(reconciler.normalize_operation_leaf(url) == reconciler.normalize_operation_leaf(item[field])
                       for field in ("url", "verified_url"))]
        if len(matches) != 1:
            raise Unverified("operation_identity_unmatched_or_ambiguous")
        return matches[0]["method"], matches[0]["verified_url"]

    operations = {}
    for group in (row.get("operations", []), observed.get("operations", [])):
        seen = set()
        for operation in group:
            key = match(operation)
            if key in seen:
                raise Unverified("duplicate_operation_identity")
            seen.add(key)
            if key not in operations:
                op = deepcopy(operation)
                op["endpoint"] = key[1]
                raw(op)["operation_url"] = key[1]
                operations[key] = op
    if set(operations) != {(item["method"], item["verified_url"]) for item in detail["operations"]}:
        raise Unverified("verified_operation_missing_list_spec")
    row["operations"] = list(operations.values())
    return row


def impact(before, after):
    if before == after:
        return []
    if before is None:
        return ["discovery", "operation_contract", "access_metadata"]
    kinds = []
    if any(before.get(k) != after.get(k) for k in PUBLIC_FIELDS) or list_view(before) != list_view(after):
        kinds.append("discovery")
    if before.get("operations") != after.get("operations"):
        kinds.append("operation_contract")
    if any(raw(before).get(k) != raw(after).get(k) for k in LIST_FIELDS if k.startswith(("is_charged", "is_confirmed"))):
        kinds.append("access_metadata")
    return kinds


def reconcile(root, base, observed, evidence, proof, base_digest, maximum, fetch=fetch_detail):
    root.mkdir(parents=True, exist_ok=True)
    (root / "details").mkdir(exist_ok=True)
    key = {"observation_id": proof["observation_id"], "canonical_sha256": base_digest, "policy": POLICY}
    state = checkpoint(root, key)

    def save():
        write(root / "checkpoint.json", state)

    def debit():
        state["requests"] += 1
        save()

    save()
    budget = Budget(maximum, debit)
    # A successful importer can still stop on an unexpectedly empty page. The
    # producer does not attest its upstream denominator; hold obvious collapses.
    previous_count = evidence.get("baseline", {}).get("records", 0)
    complete_list = (bool(observed) and evidence["snapshot"]["records"] == len(observed)
                     and len(observed) * 10 >= previous_count * 9
                     and evidence["collection"].get("complete", True) is True)
    changes = list_diff(base, observed)
    # A rotating small sample covers some detail-only changes without trusting list timestamps.
    stable = sorted(key for key in (observed.keys() & base.keys()) - changes.keys()
                    if raw(observed[key]).get("api_type") == "REST")
    if complete_list and stable:
        day = int(proof["observed_at"][:10].replace("-", ""))  # deterministic across retries
        ranked = sorted(stable, key=lambda key: digest(f"{day}:{key}".encode()))
        changes.update(dict.fromkeys(ranked[:3], "periodic"))
    candidate, results, impacts = dict(base), {}, Counter()
    for identity in sorted(changes, key=lambda key: (state["attempts"].get(key, 0), changes[key] != "periodic",
                                                      digest(key.encode()))):
        action = changes[identity]
        absent = action == "possibly_removed"
        incoming = observed.get(identity)
        result = results[identity] = {"list_diff": action, "disposition": "pending"}
        if not complete_list:
            result["reason"] = "incomplete_list"
            continue
        # No detail revision is authenticated by the list. Scope the fingerprint
        # to the observation instead of reusing yesterday's claim indefinitely.
        fingerprint = digest(encode([POLICY, key["observation_id"], absent, incoming]))
        try:
            record = cached(root, state["details"], identity, fingerprint)
            if record is None:
                if budget.used >= maximum:
                    raise OutOfBudget
                state["attempts"][identity] = state["attempts"].get(identity, 0) + 1
                detail = fetch(identity, raw(incoming or {}).get("api_type"), absent, budget)
                record_value = {"identity": identity, "fingerprint": fingerprint, "detail": detail}
                address = digest(encode(record_value))
                write(root / "details" / f"{address}.json", record_value)
                state["details"][identity] = address
                save()
            else:
                detail, address = record
            result["detail_sha256"] = address
            if absent:
                result["reason"] = detail["kind"]  # retain last-good rows even on a positive tombstone hint
                continue
            updated = apply_detail(base.get(identity), incoming, detail)
            candidate[identity] = updated
            result["consumer_impact"] = impact(base.get(identity), updated)
            impacts.update(result["consumer_impact"])
            result["disposition"] = "verified_unchanged" if updated == base.get(identity) else "verified_update"
        except OutOfBudget:
            result["reason"] = "request_budget"
        except Unverified as exc:
            result.update(reason=str(exc), error=True)
    save()
    # Prior workflow artifacts retain their original cache; ship only current references.
    addresses = set(state["details"].values())
    for path in (root / "details").glob("*.json"):
        if path.stem not in addresses:
            path.unlink()
    write(root / "candidate.registry.json", [candidate[key] for key in sorted(candidate)])
    pending = sum(item["disposition"] == "pending" for item in results.values())
    report = {"status": "pending" if pending or not complete_list else "complete", "key": key,
              "observation": proof, "list_integrity": "count_matched" if complete_list else "incomplete",
              "stable_not_revalidated": len(observed) - sum(kind != "possibly_removed" for kind in changes.values()),
              "candidate_sha256": digest((root / "candidate.registry.json").read_bytes()),
              "counts": dict(Counter(changes.values())), "pending": pending,
              "errors": sum(item.get("error", False) for item in results.values()),
              "requests_used": budget.used, "requests_total": state["requests"], "request_budget": maximum,
              "consumer_impact": dict(impacts), "per_id": results}
    write(root / "evidence.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--default-branch", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--budget", type=int, default=60, choices=range(0, 121), metavar="0..120")
    args = parser.parse_args()
    # Outputs must never be placed in the canonical data directory.
    if args.output.resolve().is_relative_to(CANONICAL.parent.resolve()):
        parser.error("output cannot be inside the data directory")
    args.output.mkdir(parents=True, exist_ok=True)
    try:
        manifest = json.loads(Path("manifest.json").read_bytes())
        (asset,) = [item for item in manifest["artifacts"] if item["path"] == CANONICAL.as_posix()]
        base = CANONICAL.read_bytes()
        base_digest = digest(base)
        if base_digest != asset["sha256"] or len(base) != asset["bytes"]:
            raise ValueError("canonical_digest_mismatch")
        baseline = rows_by_id(json.loads(base))
        del base
        observed, evidence, proof = latest_observation(args.repository, args.default_branch)
        report = reconcile(args.output, baseline, rows_by_id(observed), evidence, proof, base_digest, args.budget)
    except (ValueError, OSError, KeyError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        # Exception texts may contain upstream response data or untrusted paths.
        report = {"status": "pending", "reason": "input_or_state_unavailable", "error_type": type(exc).__name__}
        write(args.output / "evidence.json", report)
    counts = report.get("counts", {})
    zero = 0 if "counts" in report else "unknown"
    line = (f"catalogue-shadow status={report['status']} added={counts.get('added', zero)} "
            f"changed={counts.get('changed', zero)} possibly_removed={counts.get('possibly_removed', zero)} "
            f"pending={report.get('pending', 'unknown')} errors={report.get('errors', 'unknown')} "
            f"requests={report.get('requests_used', 0)}/{args.budget}")
    print(line)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        summary_fields = {key: value for key, value in report.items() if key != "per_id"}
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write(f"## Shadow catalogue (no promotion)\n\n`{line}`\n\n```json\n"
                         f"{json.dumps(summary_fields, indent=2, sort_keys=True)}\n```\n")
    return int("reason" in report)


if __name__ == "__main__":
    raise SystemExit(main())
