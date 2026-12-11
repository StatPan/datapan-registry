#!/usr/bin/env python3
"""Rebuild one read-only candidate from a pinned base and verified detail records."""

import argparse
import csv
import datetime as dt
from collections import Counter
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import unicodedata
from urllib.parse import urlsplit
import zipfile

from catalogue_shadow_detail import Budget, OutOfBudget, Throttled, Transient, Unverified, fetch_detail, probe_url_allowed
from catalogue_shadow_input import latest_observation

POLICY = "catalogue-shadow-v3"
CACHE_TTL = dt.timedelta(days=14)
CANONICAL = Path("data/data-go-kr.registry.json")
LIST_FIELDS = ("list_title", "desc", "org_cd", "org_nm", "api_type", "data_format",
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
    return " ".join(unicodedata.normalize("NFC", value).split()) if isinstance(value, str) else value


def keywords(value):
    if not isinstance(value, str) or not value.strip():
        return []
    try:
        parts = next(csv.reader([value], skipinitialspace=True, strict=True))
    except csv.Error:
        parts = value.split(",")
    return list(dict.fromkeys(term for part in parts if (term := normalized(part.strip().strip('"')))))


def list_field(row, field):
    value = raw(row).get(field)
    if field == "keywords" and isinstance(value, str):
        return sorted(keywords(value))
    return normalized(value)


def list_view(row):
    return [list_field(row, field) for field in LIST_FIELDS]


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
    return {"key": key, "requests": 0, "attempts": {}, "review": {}}


def detail_fingerprint(incoming, action, observation):
    # The list timestamp hints at revisions, but does not prove detail freshness.
    # TTL and observation-scoped periodic sampling bound cross-week reuse.
    if action in {"added", "changed"} and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(raw(incoming).get("updated_at"))):
        stable = deepcopy(incoming)
        for row in [stable, *stable.get("operations", [])]:
            raw(row).pop("request_cnt", None)
        return digest(encode([POLICY, stable]))
    return digest(encode([POLICY, observation, action == "possibly_removed", incoming]))


def load_details(directory, now):
    details = {}
    for path in sorted(directory.glob("*.json")):
        try:
            data = path.read_bytes()
            if digest(data) != path.stem:
                raise ValueError("cache_address_mismatch")
            record = json.loads(data)
            checked = dt.datetime.fromisoformat(record["verified_at"])
            if not now - CACHE_TTL <= checked <= now:
                raise ValueError("cache_expired")
            detail = record["detail"]
            if detail["kind"] not in {"upstream_missing", "upstream_present"} and not (
                detail["kind"] == "rest" and detail["operations"] and all(
                    op["method"] in {"GET", "POST"} and probe_url_allowed(op["url"])
                    and probe_url_allowed(op["verified_url"]) for op in detail["operations"]
                )
            ):
                raise ValueError("cache_invalid_detail")
            key = (record["identity"], record["fingerprint"])
            if key not in details or checked > details[key][2]:
                details[key] = (detail, path.stem, checked)
        except (OSError, ValueError, KeyError, TypeError):
            pass  # Invalid/mismatched records are misses, never review dispositions.
    return details


def route(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), parts.path or "/", parts.query


def apply_detail(previous, observed, detail):
    if detail["kind"] != "rest" or any(raw(observed).get(k) == "Y" for k in ("is_deleted", "is_list_deleted")):
        raise Unverified("list_detail_conflict")
    if previous and any(raw(previous).get(k) == "Y" for k in ("is_deleted", "is_list_deleted")):
        raise Unverified("existing_tombstone_requires_review")
    row = deepcopy(previous or observed)
    field_updates = {key: raw(observed).get(key) for key in (*LIST_FIELDS, "new_category_nm", "category_nm")
                     if list_field(row, key) != list_field(observed, key)}
    if any(value in (None, "") for value in field_updates.values()):
        raise Unverified("list_field_clear_requires_review")
    before_raw = dict(raw(row))
    raw(row).update(field_updates)
    for key, source_key in PUBLIC_FIELDS.items():
        if source_key in field_updates:
            old_value = before_raw.get(source_key) or (before_raw.get("title") if key == "title" else None)
            if not row.get(key) or normalized(row[key]) == normalized(old_value):
                row[key] = normalized(field_updates[source_key])
    if {"new_category_nm", "category_nm"} & field_updates.keys():
        old_category = before_raw.get("new_category_nm") or before_raw.get("category_nm")
        if not row.get("source_category") or normalized(row["source_category"]) == normalized(old_category):
            row["source_category"] = normalized(raw(row).get("new_category_nm") or raw(row).get("category_nm"))
    if "keywords" in field_updates:
        old_keywords = set(keywords(before_raw.get("keywords")))
        curated = [term for term in row.get("source_keywords", []) if normalized(term) not in old_keywords]
        updated = keywords(raw(row)["keywords"])
        row["source_keywords"] = updated + [term for term in curated if normalized(term) not in updated]

    def indexed(group):
        operations = {}
        for op in group:
            url = op.get("endpoint") or raw(op).get("operation_url") or ""
            # The operation manifest interprets a missing REST verb as GET.
            verb = str(op.get("http_method") or op.get("method") or "GET").upper()
            try:
                matches = [(item["method"], item["verified_url"]) for item in detail["operations"]
                           if verb == item["method"]
                           and route(url) in (route(item["url"]), route(item["verified_url"]))]
            except ValueError:
                raise Unverified("operation_route_invalid") from None
            if len(matches) != 1 or matches[0] in operations:
                raise Unverified("operation_identity_unmatched_or_ambiguous")
            operations[matches[0]] = op
        return operations

    old = indexed(previous.get("operations", [])) if previous else {}
    new = indexed(observed.get("operations", []))
    if old.keys() - new.keys() or set(new) != {(item["method"], item["verified_url"]) for item in detail["operations"]}:
        raise Unverified("verified_operation_missing_list_spec")
    operations = {}
    for key in dict.fromkeys([*old, *new]):
        upstream = new[key]
        prior = old.get(key)
        if key[0] != "GET":  # The current registry schema cannot represent REST POST.
            raise Unverified("operation_method_not_representable")
        if prior and any(prior.get(field, []) != upstream.get(field, [])
                         for field in ("request_params", "response_params")):
            # The gateway probe proves a route, not parameter compatibility.
            raise Unverified("operation_parameter_contract_requires_review")
        op = deepcopy(prior or upstream)
        op["endpoint"] = key[1]
        if upstream.get("http_method"):
            op["http_method"] = key[0]
        raw(op)["operation_url"] = key[1]
        operations[key] = op
    row["operations"] = list(operations.values())
    return row


def impact(before, after):
    if before == after:
        return []
    if before is None:
        return ["discovery", "operation_contract", "access_metadata"]
    kinds = []
    if any(before.get(k) != after.get(k) for k in (*PUBLIC_FIELDS, "source_keywords", "source_category")) or list_view(before) != list_view(after):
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
    now = dt.datetime.now(dt.timezone.utc)
    details = load_details(root / "details", now)
    cache_hits = 0
    budget = Budget(maximum, debit)
    collection = evidence["collection"]
    count_matched = bool(observed) and evidence["snapshot"]["records"] == len(observed)
    usable_list = count_matched and collection.get("complete") is not False
    # This collector artifact has no independent upstream end-of-list proof.
    changes = list_diff(base, observed)
    # A rotating small sample covers some detail-only changes without trusting list timestamps.
    stable = sorted(key for key in (observed.keys() & base.keys()) - changes.keys()
                    if raw(observed[key]).get("api_type") == "REST")
    if usable_list and stable:
        day = int(proof["observed_at"][:10].replace("-", ""))  # deterministic across retries
        ranked = sorted(stable, key=lambda key: (raw(base[key]).get("updated_at") == raw(observed[key]).get("updated_at"),
                                                digest(f"{day}:{key}".encode())))
        changes.update(dict.fromkeys(ranked[:3], "periodic"))
    candidate, results, impacts = dict(base), {}, Counter()
    for identity in sorted(changes, key=lambda key: (state["attempts"].get(key, 0), changes[key] != "periodic",
                                                      digest(key.encode()))):
        action = changes[identity]
        absent = action == "possibly_removed"
        incoming = observed.get(identity)
        result = results[identity] = {"list_diff": action, "disposition": "retry_pending"}
        if not usable_list:
            result["reason"] = "incomplete_list"
            continue
        kind = raw(incoming or {}).get("api_type")
        if not absent and kind != "REST":
            result.update(disposition="unsupported_coverage" if kind == "LINK" else "needs_review",
                          reason="unsupported_detail_kind")
            continue
        if identity in state["review"]:
            result.update(disposition="needs_review", reason=state["review"][identity], error=True)
            continue
        fingerprint = detail_fingerprint(incoming, action, key["observation_id"])
        try:
            cache_key = (identity, fingerprint)
            record = details.get(cache_key)
            if record is None:
                if budget.used >= maximum:
                    raise OutOfBudget
                state["attempts"][identity] = state["attempts"].get(identity, 0) + 1
                detail = fetch(identity, kind, absent, budget)
                checked = dt.datetime.now(dt.timezone.utc)
                record_value = {"identity": identity, "fingerprint": fingerprint, "detail": detail,
                                "verified_at": checked.isoformat()}
                address = digest(encode(record_value))
                write(root / "details" / f"{address}.json", record_value)
                details[cache_key] = (detail, address, checked)
            else:
                detail, address, _ = record
                cache_hits += 1
            result["detail_sha256"] = address
            if absent:
                # Direct presence is conclusive for retention, never an absence-based inference.
                result.update(disposition="checked_retained" if detail["kind"] == "upstream_present" else "needs_review",
                              reason=detail["kind"])
                continue
            updated = apply_detail(base.get(identity), incoming, detail)
            candidate[identity] = updated
            result["consumer_impact"] = impact(base.get(identity), updated)
            impacts.update(result["consumer_impact"])
            result["disposition"] = "verified_unchanged" if updated == base.get(identity) else "verified_update"
        except Throttled:
            result["reason"] = "upstream_throttled"
        except OutOfBudget:
            result["reason"] = "request_budget"
        except Transient as exc:
            result.update(reason=str(exc), error=True)
        except Unverified as exc:
            result.update(disposition="needs_review", reason=str(exc), error=True)
            if record is None:  # Keep queue dispositions in the checkpoint, not the detail cache.
                state["review"][identity] = str(exc)
                save()
    save()
    # Prior workflow artifacts retain their original cache; ship only unexpired verified records.
    addresses = {record[1] for record in details.values()}
    for path in (root / "details").glob("*.json"):
        if path.stem not in addresses:
            path.unlink()
    write(root / "candidate.registry.json", [candidate[key] for key in sorted(candidate)])
    dispositions = Counter(item["disposition"] for item in results.values())
    pending = dispositions["retry_pending"]
    observed_at = dt.datetime.fromisoformat(proof["observed_at"])
    oldest_age = max(0, int((dt.datetime.now(dt.timezone.utc) - observed_at).total_seconds())) if pending else None
    report = {"status": "pending", "key": key,
              "observation": proof, "list_integrity": "count_matched" if count_matched else "count_mismatch",
              "list_completeness": "unknown" if usable_list else "incomplete",
              "dispositions": dict(dispositions), "oldest_retry_pending_age_seconds": oldest_age,
              "stable_not_revalidated": len(observed) - sum(kind != "possibly_removed" for kind in changes.values()),
              "candidate_sha256": digest((root / "candidate.registry.json").read_bytes()),
              "counts": dict(Counter(changes.values())), "pending": pending,
              "errors": sum(item.get("error", False) for item in results.values()),
              "errors_by_class": dict(Counter(item["reason"] for item in results.values() if item.get("error"))),
              "cache_hits": cache_hits,
              "requests_used": budget.used, "requests_total": state["requests"], "request_budget": maximum,
              "consumer_impact": dict(impacts), "per_id": results}
    write(root / "evidence.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--default-branch", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--budget", type=int, default=180, choices=range(0, 361), metavar="0..360")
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
            f"pending={report.get('pending', 'unknown')} "
            f"needs_review={report.get('dispositions', {}).get('needs_review', zero)} "
            f"unsupported_coverage={report.get('dispositions', {}).get('unsupported_coverage', zero)} "
            f"checked_retained={report.get('dispositions', {}).get('checked_retained', zero)} "
            f"oldest_pending_age_s={report.get('oldest_retry_pending_age_seconds', '-')} errors={report.get('errors', 'unknown')} "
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
