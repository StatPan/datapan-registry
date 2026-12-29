#!/usr/bin/env python3
"""Rebuild one read-only candidate from a pinned base and verified detail records."""

import argparse
import csv
import datetime as dt
from collections import Counter
from copy import deepcopy
from functools import partial
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import unicodedata
from urllib.parse import urlsplit
import zipfile

import atomic_output
import operation_document_evidence

from catalogue_shadow_detail import (
    LINK_INVALID, LINK_UNKNOWN_HOST, Budget, LinkHold, OutOfBudget, Throttled, Transient, Unverified,
    fetch_detail, gateway_https, link_hold_diagnostic, probe_url_allowed, validate_link_url,
)
from catalogue_shadow_input import latest_observation
from official_request_requiredness import load_proof, retain_list_omissions, validate_dataset

import seoul_oa109_operation_declaration as seoul

POLICY = "catalogue-reconcile-v9"
DOCUMENTS = Path(__file__).resolve().parents[1] / "reports/operation-document-evidence/v2"
DECLARATIONS = seoul.DECLARATION_PATH.parent
RIGHTS_FIELDS = ("ownership_grounds", "share_scope_nm", "license", "lic", "third_party_rights",
                 "license_type", "rights", "is_charged")
FRESH = dt.timedelta(hours=24)
CACHE_TTL = dt.timedelta(days=14)
CANONICAL = Path("data/data-go-kr.registry.json")
LIST_FIELDS = ("list_title", "desc", "org_cd", "org_nm", "api_type", "data_format",
               "keywords", "new_category_cd", "new_category_nm", "category_nm", "is_confirmed_for_dev_nm",
               "is_confirmed_for_prod_nm", "is_deleted", "is_list_deleted", *RIGHTS_FIELDS)
PUBLIC_FIELDS = {"title": "list_title", "description": "desc", "organization": "org_nm"}


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write(path, value):
    atomic_output.atomic_write(path, encode(value))


def repair_unicode(value):
    # JSON escape sequences can carry lone UTF-16 surrogates even when the
    # collector archive itself is valid UTF-8. Preserve ordinary Unicode.
    if isinstance(value, str):
        return re.sub(r"[\ud800-\udfff]", "\ufffd", value)
    if isinstance(value, list):
        return [repair_unicode(item) for item in value]
    if isinstance(value, dict):
        return {key: repair_unicode(item) for key, item in value.items()}
    return value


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


def operation_address(op):
    return (str(op.get("http_method") or op.get("method") or "GET").upper(),
            normalized(op.get("endpoint") or raw(op).get("operation_url") or ""))


def operation_urls(row):
    return sorted(map(operation_address, row.get("operations", [])))


def parameters(op, field):
    return sorted(encode({key: normalized(value) for key, value in param.items()})
                  if isinstance(param, dict) else encode(normalized(param)) for param in op.get(field, []))


def operation_view(row):
    return sorted((str(op.get("http_method") or op.get("method") or "GET").upper(),
                   normalized(op.get("endpoint") or raw(op).get("operation_url") or ""),
                   parameters(op, "request_params"), parameters(op, "response_params"))
                  for op in row.get("operations", []))


def rights_view(row, field):
    value = list_field(row, field)
    return "free" if field == "is_charged" and value in ("N", "무료") else value


def list_diff(base, observed, *, operation_deltas=True, requiredness=None):
    return ({key: "added" for key in observed.keys() - base.keys()}
            | {key: "changed" for key in observed.keys() & base.keys()
               if (list_view(base[key]) != list_view(observed[key]) or
                   (operation_deltas and list_field(observed[key], "api_type") == "REST"
                    and operation_view(base[key]) != operation_view(
                        retain_list_omissions(base[key], observed[key], requiredness or {})))) }
            | {key: "possibly_removed" for key in base.keys() - observed.keys()})


def checkpoint_link_diagnostics(state):
    # The string-valued review map remains authoritative. Ignore orphaned or
    # unrecognized diagnostics; only the allowlisted fields can be republished.
    stored = state.get("link_hold_diagnostics")
    if not isinstance(stored, dict):
        return {}
    diagnostics = {}
    for identity, reason in state["review"].items():
        diagnostic = link_hold_diagnostic(reason, stored.get(identity))
        if diagnostic is not None:
            diagnostics[identity] = diagnostic
    return diagnostics


def change_signature(identity, action, incoming, *, fresh=False):
    """Observation-independent digest of an identity's unresolved LIST delta."""
    if incoming is None or action == "possibly_removed":
        return digest(encode([POLICY, "possibly_removed", identity]))
    if fresh:
        ops = [
            [
                method,
                endpoint,
                [p.decode("utf-8") for p in req],
                [p.decode("utf-8") for p in resp],
            ]
            for method, endpoint, req, resp in operation_view(incoming)
        ]
    else:
        ops = operation_urls(incoming)
    return digest(encode([POLICY, action, identity, list_view(incoming), ops]))


def _validated_pending_since(raw_value):
    cleaned = {}
    if not isinstance(raw_value, dict):
        return cleaned
    for identity, entry in raw_value.items():
        if not isinstance(identity, str) or not isinstance(entry, dict):
            continue
        first_at = entry.get("first_pending_at")
        change_sha = entry.get("change_sha256")
        list_diff_kind = entry.get("list_diff")
        if (
            isinstance(first_at, str)
            and isinstance(change_sha, str)
            and len(change_sha) == 64
            and isinstance(list_diff_kind, str)
        ):
            try:
                parsed = dt.datetime.fromisoformat(first_at)
                if parsed.tzinfo is not None:
                    cleaned[identity] = {
                        "first_pending_at": first_at,
                        "change_sha256": change_sha,
                        "list_diff": list_diff_kind,
                    }
            except ValueError:
                continue
    return cleaned


def checkpoint(root, key, *, carry_attempts=False):
    attempts, review, diagnostics, pending_since = {}, {}, {}, {}
    path = root / "checkpoint.json"
    if path.exists():
        old = json.loads(path.read_bytes())
        if old["key"] == key:
            old.setdefault("pending_since", {})
            return old
        if "link_hold_diagnostics" in old:
            # The rotated checkpoint is published too: redact the active file
            # before renaming it into the output artifact.
            safe = checkpoint_link_diagnostics(old)
            if safe:
                old["link_hold_diagnostics"] = safe
            else:
                del old["link_hold_diagnostics"]
            write(path, old)
        if carry_attempts and old["key"].get("policy") == key["policy"]:
            # Prefer previously unattempted delta rows on a new daily observation;
            # preserve cumulative pending start timestamps for identical unchanged LIST deltas.
            attempts = old["attempts"]
            pending_since = _validated_pending_since(old.get("pending_since"))
            if old["key"].get("observation_id") == key["observation_id"]:
                review = old["review"]
                diagnostics = old.get("link_hold_diagnostics", {})
        path.replace(root / "previous-checkpoint.json")
    state = {
        "key": key,
        "requests": 0,
        "attempts": attempts,
        "review": review,
        "pending_since": pending_since,
    }
    if diagnostics:
        state["link_hold_diagnostics"] = diagnostics
    return state


def detail_fingerprint(incoming, action, observation, *, fresh=False):
    if fresh:
        return digest(encode([POLICY, observation, action, incoming]))
    # The list timestamp hints at revisions, but does not prove detail freshness.
    # TTL and observation-scoped periodic sampling bound cross-week reuse.
    if action in {"added", "changed"} and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(raw(incoming).get("updated_at"))):
        stable = deepcopy(incoming)
        for row in [stable, *stable.get("operations", [])]:
            raw(row).pop("request_cnt", None)
        return digest(encode([POLICY, stable]))
    return digest(encode([POLICY, observation, action == "possibly_removed", incoming]))


def load_details(directory, now, *, ttl=CACHE_TTL, link_hosts=frozenset()):
    details = {}
    for path in sorted(directory.glob("*.json")):
        try:
            data = path.read_bytes()
            if digest(data) != path.stem:
                raise ValueError("cache_address_mismatch")
            record = json.loads(data)
            checked = dt.datetime.fromisoformat(record["verified_at"])
            if not now - ttl <= checked <= now:
                raise ValueError("cache_expired")
            detail = record["detail"]
            if detail["kind"] == "link":
                if not detail["urls"] or any(urlsplit(url).hostname not in link_hosts for url in detail["urls"]):
                    raise ValueError("cache_invalid_link")
            elif detail["kind"] not in {"upstream_missing", "upstream_present"} and not (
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
    parts = urlsplit(gateway_https(url))
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), parts.path or "/", parts.query


def check_link_contract(prior, incoming):
    if any(prior.get(key) != incoming.get(key)
           for key in ("name", "http_method", "method", "request_params", "response_params")):
        raise Unverified("link_operation_contract_requires_review")


def url_declared(value):
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def declared_portal_dataset_ids(directory=DECLARATIONS):
    """Conservatively hold every declared dataset outside the exact Seoul exception."""
    if not directory.is_dir():
        raise ValueError("declaration_directory_missing")
    identities = set()
    # Non-recursive: exact superseded bytes are archival, not declarations.
    for path in sorted(directory.glob("*.json")):
        document = json.loads(path.read_bytes())
        if not isinstance(document, dict):
            raise ValueError("declaration_document_invalid")
        if document.get("schema_version") == "datapan.provider-operation-historical-subject-snapshot.v1":
            continue
        subject = document.get("subject")
        identity = subject.get("portal_dataset_id") if isinstance(subject, dict) else None
        if not isinstance(identity, str) or not re.fullmatch(r"[0-9]+", identity):
            raise ValueError("declaration_subject_invalid")
        identities.add(identity)
    return frozenset(identities)


reviewed_seoul_target = seoul.reviewed_seoul_target


def validate_reviewed_seoul_owners(rows, *, legacy):
    try:
        seoul.validate_reviewed_seoul_owners(rows.values(), legacy=legacy)
    except seoul.DeclarationError as exc:
        raise Unverified(str(exc)) from exc


def apply_reviewed_seoul_transition(previous):
    try:
        return {**deepcopy(previous), "operations": seoul.active_link_operations(previous)}
    except (KeyError, TypeError, ValueError):
        try:
            return seoul.migrate_superseded_subject_row(previous)
        except (KeyError, TypeError, ValueError):
            try:
                seoul.validate_stored_subject_row(previous)
            except (KeyError, TypeError, ValueError) as exc:
                raise Unverified("declared_operation_contract") from exc
            return deepcopy(previous)


def reviewed_seoul_link(previous, observed, detail, row, result, owner_rows):
    """Check ownership and apply only the pinned OA-109 legacy-to-active projection."""
    identity = row.get("id")
    urls = detail["urls"]
    mentioned = set().union(*(seoul.reviewed_seoul_ids(url) for url in urls))
    if not mentioned and identity not in seoul.REVIEWED_OA_OWNERS.values():
        return None
    if len(mentioned) != 1:
        raise Unverified("reviewed_seoul_link_identity_mismatch")
    oa, = mentioned
    target = reviewed_seoul_target(oa)
    if (seoul.REVIEWED_OA_OWNERS[oa] != identity or urls != [target] or not previous
            or observed.get("provider") != "data.go.kr" or previous.get("provider") != "data.go.kr"
            or observed.get("id") != identity or raw(observed).get("list_id") != identity
            or not raw(previous).get("id") or raw(observed).get("id") != raw(previous).get("id")
            or observed.get("source", {}).get("system") != "data.go.kr"
            or raw(observed).get("api_type") != "LINK"
            or any(not isinstance(detail.get(field), str) or not re.fullmatch(r"[0-9a-f]{64}", detail[field])
                   for field in ("catalog_sha256", "page_sha256", "resolver_sha256"))):
        raise Unverified("reviewed_seoul_link_identity_mismatch")
    address_fields = ("operation_url", "end_point_url")
    declarations = [raw(observed).get(key) for key in address_fields]
    incoming = observed.get("operations", [])
    if len(incoming) > 1:
        raise Unverified("reviewed_seoul_link_identity_mismatch")
    if incoming:
        op, = incoming
        if op.get("endpoint") != target:
            raise Unverified("reviewed_seoul_link_identity_mismatch")
        declarations.extend(raw(op).get(key) for key in address_fields)
    if any(url_declared(value) and value != target for value in declarations):
        raise Unverified("reviewed_seoul_link_identity_mismatch")
    if identity != seoul.DECLARATION["subject"]["portal_dataset_id"]:
        # The other owners already have one canonical link. Do not synthesize
        # a link or use this migration to prune any other historical endpoints.
        try:
            kept = seoul.reviewed_metadata_owner(previous, target)
        except seoul.DeclarationError as exc:
            raise Unverified(str(exc)) from exc
        if incoming:
            check_link_contract(kept, incoming[0])
        return row
    updated = apply_reviewed_seoul_transition(previous)
    if incoming:
        check_link_contract(updated["operations"][0], incoming[0])
    if updated == previous and list_view(previous) != list_view(observed):
        raise Unverified("reviewed_seoul_list_metadata_requires_review")
    if updated != previous:
        if owner_rows is None:
            raise Unverified("reviewed_seoul_owner_set_mismatch")
        validate_reviewed_seoul_owners(owner_rows, legacy=True)
        validate_reviewed_seoul_owners({**owner_rows, identity: updated}, legacy=False)
    # Publish only the reviewed inventory correction. A changed list remains
    # visible as a separate review hold on the next reconciliation.
    if result is not None and updated != previous:
        result["link_convergence"] = {"before": operation_urls(previous), "after": operation_urls(updated),
                                      "collector_url_absent": not incoming and not any(map(url_declared, declarations))}
    return updated


def converge_link(previous, observed, detail, row, result, declared_ids=None):
    if declared_ids is None:
        declared_ids = declared_portal_dataset_ids()
    if row.get("id") in declared_ids:
        raise Unverified("declared_operation_contract")
    # List metadata can bind the dataset without supplying a URL. Only the
    # current portal resolver (not legacy HTML controls) can prove a singleton.
    resolver = detail.get("resolver_sha256")
    if (not previous or not isinstance(resolver, str) or not re.fullmatch(r"[0-9a-f]{64}", resolver)
            or len(detail["urls"]) != 1 or list_field(observed, "api_type") != "LINK"
            or observed.get("id") != previous.get("id") or not observed.get("id")
            or raw(observed).get("list_id") != observed["id"]):
        raise Unverified("link_operation_identity_unmatched")
    target = validate_link_url(detail["urls"][0])
    # LINK endpoints already use an exact comparison: no route aliases,
    # decoding, or query rewriting can authorize pruning the old inventory.
    operations = row.get("operations", [])
    matches = [op for op in operations if op.get("endpoint") == target]
    if len(operations) <= 1 or len(matches) != 1:
        raise Unverified("link_operation_identity_unmatched")
    kept, = matches
    incoming = observed.get("operations", [])
    if len(incoming) > 1:
        raise Unverified("link_operation_identity_unmatched")
    # guide_url is documentation, not an operation declaration.
    address_fields = ("operation_url", "end_point_url")
    list_urls = [raw(observed).get(key) for key in address_fields]
    if incoming:
        op, = incoming
        incoming_urls = [op.get("endpoint"), *(raw(op).get(key) for key in address_fields)]
        if not any(map(url_declared, incoming_urls)):
            raise Unverified("link_operation_identity_unmatched")
        list_urls.extend(incoming_urls)
        check_link_contract(kept, op)
    declarations = [value for value in list_urls if url_declared(value)]
    if any(value != target for value in declarations):
        raise Unverified("link_operation_identity_unmatched")
    row["operations"] = [kept]
    if result is not None:
        result["link_convergence"] = {"before": operation_urls(previous),
                                      "after": operation_urls(row),
                                      "collector_url_absent": not declarations}
    return row


def apply_detail(previous, observed, detail, *, result=None, declared_ids=None, owner_rows=None):
    if any(raw(observed).get(k) == "Y" for k in ("is_deleted", "is_list_deleted")):
        raise Unverified("upstream_tombstone_requires_review")
    if previous and any((rights_view(previous, k) != rights_view(observed, k)
                         and not (k == "ownership_grounds" and list_field(previous, k) in (None, "")
                                  and bool(list_field(observed, k))))
                        or previous.get(k) != observed.get(k) for k in RIGHTS_FIELDS):
        raise Unverified("license_or_rights_change")
    if previous and list_field(previous, "api_type") != list_field(observed, "api_type"):
        raise Unverified("operation_kind_change")
    if previous and any(raw(previous).get(k) == "Y" for k in ("is_deleted", "is_list_deleted")):
        raise Unverified("existing_tombstone_requires_review")
    row = deepcopy(previous or observed)
    field_updates = {key: raw(observed).get(key) for key in LIST_FIELDS
                     if list_field(row, key) != list_field(observed, key)}
    if any(value in (None, "") for key, value in field_updates.items()
           if key not in {"new_category_nm", "category_nm"}):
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
            category = normalized(raw(row).get("new_category_nm") or raw(row).get("category_nm"))
            if category:
                row["source_category"] = category
            else:
                row.pop("source_category", None)
    if "keywords" in field_updates:
        old_keywords = set(keywords(before_raw.get("keywords")))
        curated = [term for term in row.get("source_keywords", []) if normalized(term) not in old_keywords]
        updated = keywords(raw(row)["keywords"])
        row["source_keywords"] = updated + [term for term in curated if normalized(term) not in updated]

    if detail["kind"] == "link":
        def link_urls(item):
            return [op.get("endpoint") for op in item.get("operations", [])]

        detail_urls = detail["urls"]
        if (not detail_urls or not all(isinstance(url, str) for url in detail_urls)
                or (detail.get("resolver_sha256") and len(detail_urls) != 1)):
            raise Unverified("link_operation_identity_unmatched")
        reviewed = reviewed_seoul_link(previous, observed, detail, row, result, owner_rows)
        if reviewed is not None:
            return reviewed
        expected = set(detail_urls)
        # The collector omits LINK operations. Only a dataset-bound match
        # against an existing canonical contract can fill that evidence gap.
        contracts = [previous] if previous and not observed.get("operations") else [observed, *([previous] if previous else [])]
        for item in contracts:
            urls = link_urls(item)
            if len(urls) != len(expected) or not all(isinstance(url, str) for url in urls) or set(urls) != expected:
                return converge_link(previous, observed, detail, row, result, declared_ids)
        if previous:
            prior = {op["endpoint"]: op for op in previous["operations"]}
            for op in observed["operations"]:
                check_link_contract(prior[op["endpoint"]], op)
        return row
    if detail["kind"] != "rest":
        raise Unverified("list_detail_conflict")

    def indexed(group, *, observed=False):
        operations = {}
        for op in group:
            verb, url = operation_address(op)
            if observed and not probe_url_allowed(url):
                raise Unverified("operation_identity_unmatched_or_ambiguous")
            key = verb, route(url)
            if key in operations:
                raise Unverified("operation_identity_unmatched_or_ambiguous")
            operations[key] = op
        return operations

    try:
        old = indexed(previous.get("operations", [])) if previous else {}
        new = indexed(observed.get("operations", []), observed=True)
        verified = {(item["method"], route(item["verified_url"])): item for item in detail["operations"]}
    except ValueError:
        raise Unverified("operation_route_invalid") from None
    if not verified or len(verified) != len(detail["operations"]):
        raise Unverified("operation_identity_unmatched_or_ambiguous")

    # A migration requires agreement with the probed URLs, not just a match
    # against unverified Swagger aliases. Keep legacy alias matching only when
    # it does not authorize a change to an existing route inventory.
    exact = new.keys() == verified.keys()
    migrating = previous is not None and old.keys() != new.keys()
    if not exact:
        if migrating:
            raise Unverified("operation_identity_unmatched_or_ambiguous")
        aliases, matched_old = {}, {}
        for key, op in new.items():
            matches = [target for target, item in verified.items()
                       if key in (target, (item["method"], route(item["url"])))]
            if len(matches) != 1 or matches[0] in aliases:
                raise Unverified("incomplete_detail_verification" if previous else
                                 "operation_identity_unmatched_or_ambiguous")
            target, = matches
            aliases[target] = op
            if key in old:
                matched_old[target] = old[key]
        if aliases.keys() != verified.keys():
            raise Unverified("verified_operation_missing_list_spec")
        old, new = matched_old, aliases

    if migrating:
        removed, added = old.keys() - new.keys(), new.keys() - old.keys()
        # Do not treat a scheme-only change on another host as a route migration.
        if any(verb == method and before[0] != after[0] and before[1] == after[1] and before[3:] == after[3:]
               for verb, before in removed for method, after in added):
            raise Unverified("operation_identity_unmatched_or_ambiguous")
    operations = []
    scheme_upgrade = False
    order = new if migrating else dict.fromkeys([*old, *new])
    for key in order:
        upstream = new[key]
        prior = old.get(key)
        method, url = key[0], verified[key]["verified_url"]
        if method != "GET":  # The current registry schema cannot represent REST POST.
            raise Unverified("operation_method_not_representable")
        if prior and any(parameters(prior, field) != parameters(upstream, field)
                         for field in ("request_params", "response_params")):
            # The gateway probe proves a route, not parameter compatibility.
            raise Unverified("operation_parameter_contract_requires_review")
        if gateway_https(url) != url:
            raise Unverified("incomplete_detail_verification")
        if prior:
            _, before = operation_address(prior)
            if before != url:
                if exact and gateway_https(before) == url:
                    scheme_upgrade = True
                elif exact:
                    raise Unverified("operation_route_or_identity_change")
        op = deepcopy(upstream if migrating else prior or upstream)
        op["endpoint"] = url
        if upstream.get("http_method"):
            op["http_method"] = method
        raw(op)["operation_url"] = url
        operations.append(op)
    row["operations"] = operations
    if result is not None and (migrating or scheme_upgrade):
        result["route_migration"] = {"before": operation_urls(previous), "after": operation_urls(row)}
    return row


def impact(before, after):
    if before == after:
        return []
    if before is None:
        return ["discovery", "operation_contract", "access_metadata"]
    kinds = []
    if list_field(before, "ownership_grounds") != list_field(after, "ownership_grounds"):
        kinds.append("provenance")
    if any(before.get(k) != after.get(k) for k in (*PUBLIC_FIELDS, "source_keywords", "source_category")) or any(list_field(before, key) != list_field(after, key) for key in LIST_FIELDS if key != "ownership_grounds"):
        kinds.append("discovery")
    if before.get("operations") != after.get("operations"):
        kinds.append("operation_contract")
    if any(raw(before).get(k) != raw(after).get(k) for k in LIST_FIELDS if k.startswith(("is_charged", "is_confirmed"))):
        kinds.append("access_metadata")
    return kinds


ROTATION_SCHEMA = "datapan.catalogue-detail-rotation.v1"
ROTATION_CURSOR = "detail-rotation-cursor.jsonl"
ROTATION_REPORT = "detail-rotation.json"
DETAIL_WINDOW_SECONDS = 3600
OUTPUT_RESERVE_SECONDS = 60
PROMOTION_FRESHNESS_RESERVE = dt.timedelta(minutes=30)


def rotation_reason(reason):
    if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{2,100}", reason):
        return reason
    return "unclassified_detail_failure"


class DetailRotation:
    """Append one small event per outcome; independent of promotion checkpoints."""

    def __init__(self, root, proof, *, usable_list):
        self.path = root / ROTATION_CURSOR
        self.observation_id = proof["observation_id"]
        self.observed_at = dt.datetime.fromisoformat(proof["observed_at"])
        self.entries, self.queued, self.completed = {}, {}, None
        self.header, last_seen = None, None
        if self.path.exists():
            last_seen = self.restore()
        self.skip_reason = ("incomplete_list" if not usable_list else
                            "older_observation" if last_seen is not None and self.observed_at < last_seen else None)
        if self.skip_reason:
            return
        if self.header is None or (self.completed and self.completed["observation_id"] != self.observation_id):
            cycle = self.header["cycle"] + 1 if self.header else 1
            self.header = {"schema": ROTATION_SCHEMA, "cycle": cycle, "started_at": self.now()}
            self.entries, self.queued, self.completed = {}, {}, None
            write(self.path, self.header)
            last_seen = None
        if not self.completed and self.observed_at != last_seen:
            self.append({"observed_at": self.observed_at.isoformat()})

    def restore(self):
        last_seen = in_flight = None
        if self.path.stat().st_size > 16 << 20:
            raise ValueError("rotation_cursor_size_invalid")
        with self.path.open("rb+") as source:
            self.header = json.loads(source.readline())
            if (self.header["schema"] != ROTATION_SCHEMA or type(self.header["cycle"]) is not int
                    or self.header["cycle"] < 1):
                raise ValueError("rotation_cursor_schema_invalid")
            self.cursor_time(self.header["started_at"])
            while line := source.readline():
                # Ignore an interrupted final append, not a malformed full line.
                if not line.endswith(b"\n"):
                    source.truncate(source.tell() - len(line))
                    break
                event = json.loads(line)
                if self.completed:
                    raise ValueError("rotation_cursor_after_completion")
                if "observed_at" in event:
                    seen = self.cursor_time(event["observed_at"])
                    if last_seen and seen < last_seen:
                        raise ValueError("rotation_cursor_observation_regressed")
                    last_seen = seen
                    continue
                if "completed_at" in event:
                    self.cursor_time(event["completed_at"])
                    if not isinstance(event["observation_id"], str):
                        raise ValueError("rotation_cursor_observation_invalid")
                    self.completed = event
                    continue
                if "queued" in event:
                    queued = event["queued"]
                    if not isinstance(queued, list) or not all(re.fullmatch(r"[0-9]+", key) for key in queued):
                        raise ValueError("rotation_cursor_queue_invalid")
                    self.queued.update(dict.fromkeys(queued))
                    continue
                if "cancelled_before_send" in event:
                    if in_flight is None or event["cancelled_before_send"] != in_flight:
                        raise ValueError("rotation_cursor_invalid_cancellation")
                    del self.entries[in_flight]
                    in_flight = None
                    continue
                identity = event.pop("id")
                if (not re.fullmatch(r"[0-9]+", identity) or
                        (identity in self.entries and in_flight != identity)
                        or event["status"] not in {"verified_unchanged", "verified_update", "unverified", "incomplete"}
                        or event["phase"] not in {"delta", "rotation"}
                        or (event["requests"] is not None and
                            (type(event["requests"]) is not int or event["requests"] < 0))
                        or ("reason" in event and rotation_reason(event["reason"]) != event["reason"])):
                    raise ValueError("rotation_cursor_entry_invalid")
                self.cursor_time(event["attempted_at"])
                has_reason = event["status"] in {"unverified", "incomplete"}
                fields = {"phase", "observation_id", "attempted_at", "requests", "status"}
                if has_reason:
                    fields.add("reason")
                if event.keys() != fields or not isinstance(event["observation_id"], str):
                    raise ValueError("rotation_cursor_entry_invalid")
                self.entries[identity] = event
                in_flight = identity if event["requests"] is None else None
        return last_seen

    @staticmethod
    def cursor_time(value):
        timestamp = dt.datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            raise ValueError("rotation_cursor_time_unzoned")
        return timestamp

    @staticmethod
    def now():
        return dt.datetime.now(dt.timezone.utc).isoformat()

    def append(self, event):
        with self.path.open("ab") as output:
            output.write(encode(event))

    def targets(self, observed):
        # New arrivals go behind the existing queue so churn cannot starve it.
        cycle = self.header["cycle"]
        arrivals = sorted(observed.keys() - self.queued.keys(),
                          key=lambda identity: digest(f"{cycle}:{identity}".encode()))
        if arrivals:
            self.append({"queued": arrivals})
            self.queued.update(dict.fromkeys(arrivals))
        return (identity for identity in self.queued if identity in observed and identity not in self.entries)

    def begin(self, identity):
        # Write ahead of the first send. A hard interruption is not a verified
        # outcome or a claim about how many requests actually left the runner.
        self.append({"id": identity, "phase": "rotation", "status": "incomplete",
                     "reason": "attempt_interrupted", "observation_id": self.observation_id,
                     "attempted_at": self.now(), "requests": None})

    def cancel_before_send(self, identity):
        self.append({"cancelled_before_send": identity})

    def record(self, identity, phase, result, requests):
        if self.skip_reason or self.completed or identity in self.entries or not (requests or result.get("error")):
            return
        event = {"phase": phase, "observation_id": self.observation_id,
                 "attempted_at": self.now(), "requests": requests}
        disposition = result["disposition"]
        if disposition in {"verified_unchanged", "verified_update"}:
            event["status"] = disposition
        else:
            event.update(status="unverified" if result.get("error") else "incomplete",
                         reason=rotation_reason(result.get("reason")))
        self.append({"id": identity, **event})
        self.entries[identity] = event

    def report(self, observed, phase_metrics, stop_reason):
        usable_list = self.skip_reason is None
        if usable_list and not self.completed and observed.keys() <= self.entries.keys():
            self.completed = {"completed_at": self.now(), "observation_id": self.observation_id}
            self.append(self.completed)
        per_id = {identity: self.entries[identity] if usable_list and identity in self.entries else
                  {"status": "not_attempted", "reason": stop_reason}
                  for identity in sorted(observed)}
        counts = Counter(item["status"] for item in per_id.values())
        started_at = self.header["started_at"] if self.header else None
        elapsed = None if started_at is None else round((dt.datetime.fromisoformat(
            self.completed["completed_at"] if self.completed else self.now())
            - dt.datetime.fromisoformat(started_at)).total_seconds(), 1)
        return {"schema": ROTATION_SCHEMA, "verification_scope": "keyless_detail_not_runtime_call_success",
                "observation_id": self.observation_id, "list_usable": usable_list, "listed": len(observed),
                "cycle": self.header["cycle"] if self.header else None, "cycle_started_at": started_at,
                "cycle_completed_at": self.completed["completed_at"] if self.completed else None,
                "cycle_elapsed_seconds": elapsed, "attempted": len(observed) - counts["not_attempted"],
                "remaining": counts["not_attempted"], "counts": dict(counts),
                "unverified_by_reason": dict(Counter(item["reason"] for item in per_id.values()
                                                     if item["status"] == "unverified")),
                "stop_reason": stop_reason, **phase_metrics, "per_id": per_id}


def documented_operations():
    # The v2 directory contains Data.go.kr documents; other sources use source-scopes.
    pins = {}
    for path in sorted(DOCUMENTS.glob("*.json")):
        identity = operation_document_evidence._strict_read_json(path)["identity"]
        dataset = identity["dataset_id"]
        operation = identity["operation_id"]
        if (identity["source_id"] != "data_go_kr" or not re.fullmatch(r"[0-9]+", dataset)
                or not re.fullmatch(r"[0-9a-f]{64}", operation) or operation in pins.get(dataset, ())):
            raise ValueError("invalid_operation_document_identity")
        pins.setdefault(dataset, set()).add(operation)
    if not pins:
        raise ValueError("missing_operation_documents")
    return pins


def check_documented_operations(row, pins):
    # A successful probe cannot rebind a document to a replacement operation.
    # Use the manifest projection, not a route, display name or sequence alone.
    required = pins.get(row["id"])
    if not required:
        return
    manifest = importlib.import_module("generate-data-go-kr-operation-manifest")
    try:
        operations, _ = manifest.project_operations([row])
    except ValueError as exc:
        raise Unverified("operation_document_requires_review") from exc
    counts = Counter(op["operation_id"] for op in operations)
    if any(counts[key] != 1 for key in required):
        raise Unverified("operation_document_requires_review")


def check_requiredness(row, requiredness):
    try:
        validate_dataset(row, requiredness)
    except (KeyError, TypeError, ValueError):
        raise Unverified("official_requiredness_scope_requires_review") from None


def rotate_details(rotation, base, observed, budget, fetch, declared_ids, metrics, *, requiredness=None):
    requiredness = requiredness or {}
    started = time.monotonic()
    metrics["rotation_portal_slots_at_start"] = budget.remaining_portal_slots()
    used = budget.used
    attempted = 0
    stop_reason = rotation.skip_reason or "cycle_complete"
    if not rotation.skip_reason and not rotation.completed:
        for identity in rotation.targets(observed):
            incoming = observed[identity]
            kind = raw(incoming).get("api_type")
            requests_before = budget.used
            result = {"disposition": "retry_pending", "reason": "attempt_interrupted"}
            prior_debit = budget.debit

            def begin():
                rotation.begin(identity)
                budget.debit = prior_debit

            budget.debit = begin
            try:
                detail = fetch(identity, kind, False, budget,
                               list_operations=operation_urls(incoming) if kind == "REST" else ())
                previous = base.get(identity)
                aligned = retain_list_omissions(previous, incoming, requiredness) if previous else incoming
                # A keyless probe cannot re-admit changed official proof scope.
                # Validate the observed contract too: apply_detail can preserve
                # canonical operation metadata that the LIST has changed.
                check_requiredness(aligned, requiredness)
                checked = apply_detail(previous, aligned, detail, declared_ids=declared_ids, owner_rows=base)
                check_requiredness(checked, requiredness)
                if checked != previous:
                    raise Unverified("detail_differs_from_canonical")
                result["disposition"] = "verified_unchanged"
            except OutOfBudget as exc:
                stop_reason = budget.stop_reason or "request_budget"
                if stop_reason == "wall_time" and metrics.get("promotion_freshness_limited"):
                    stop_reason = "promotion_freshness_reserve"
                result["reason"] = stop_reason
                if isinstance(exc, Throttled) and budget.used > requests_before:
                    result["error"] = True
                break
            except Unverified as exc:
                result.update(error=True, reason=rotation_reason(str(exc)))
            except (ValueError, KeyError, TypeError, RecursionError):
                # Detail-only failures may not invalidate an already built candidate.
                result.update(error=True, reason="detail_contract_invalid")
            finally:
                begun = budget.debit is not begin
                budget.debit = prior_debit
                requests = budget.used - requests_before
                attempted += bool(requests)
                if begun and not requests:
                    rotation.cancel_before_send(identity)
                else:
                    rotation.record(identity, "rotation", result, requests)
    metrics.update(rotation_requests=budget.used - used, rotation_attempted=attempted,
                   rotation_wall_seconds=round(time.monotonic() - started, 2),
                   http_429=budget.throttles)
    return rotation.report(observed, metrics, stop_reason)


def reserve_promotion_freshness(budget, results, *, now=None):
    """Do not spend the handoff margin of the oldest candidate DETAIL receipt."""
    times = [dt.datetime.fromisoformat(item["verified_at"]) for item in results.values()
             if item["disposition"] == "verified_update"]
    if times and budget.deadline is not None:
        now = now or dt.datetime.now(dt.timezone.utc)
        remaining = (min(times) + FRESH - PROMOTION_FRESHNESS_RESERVE - now).total_seconds()
        cutoff = budget.clock() + max(0, remaining)
        if cutoff < budget.deadline:
            budget.deadline = cutoff
            return True
    return False


def rotation_metrics(proof, requests=0, attempted=0, elapsed=0):
    return {"observed_at": proof["observed_at"], "delta_requests": requests, "delta_attempted": attempted,
            "delta_wall_seconds": elapsed, "detail_window_seconds": DETAIL_WINDOW_SECONDS,
            "output_reserve_seconds": OUTPUT_RESERVE_SECONDS}


def write_rotation(root, diagnostics):
    write(root / ROTATION_REPORT, diagnostics)
    summary = {k: v for k, v in diagnostics.items() if k != "per_id"}
    print(f"catalogue-detail-rotation {json.dumps(summary, sort_keys=True)}")


def list_is_usable(observed, evidence):
    return (bool(observed) and evidence["snapshot"]["records"] == len(observed)
            and evidence["collection"].get("complete") is not False)


def reconcile(root, base, observed, evidence, proof, base_digest, maximum, fetch=fetch_detail, *,
              fresh=False, link_hosts=frozenset(), deadline=None, progress=None,
              rotate=False, rotation_reserve=0, requiredness=None, previous_report=None):
    pins = documented_operations()
    started = time.monotonic()
    requiredness = requiredness or {}
    declared_ids = declared_portal_dataset_ids()
    root.mkdir(parents=True, exist_ok=True)
    (root / "details").mkdir(exist_ok=True)
    key = {"observation_id": proof["observation_id"], "canonical_sha256": base_digest, "policy": POLICY}
    state = checkpoint(root, key, carry_attempts=fresh)
    # Retry pre-fix LINK rows; the deployed portal labels its JSON text/html.
    if fresh:
        state["review"] = {key: reason for key, reason in state["review"].items()
                           if reason not in {"link_invalid_response_headers", "link_operation_identity_unmatched",
                                             "license_or_rights_change", "operation_identity_unmatched_or_ambiguous"}}

    diagnostics = checkpoint_link_diagnostics(state)
    state.pop("link_hold_diagnostics", None)

    def save():
        if diagnostics:
            state["link_hold_diagnostics"] = diagnostics
        write(root / "checkpoint.json", state)

    def debit():
        state["requests"] += 1
        save()

    save()
    now = dt.datetime.now(dt.timezone.utc)
    details = load_details(root / "details", now, ttl=FRESH if fresh else CACHE_TTL, link_hosts=link_hosts)
    cache_hits = 0
    budget = Budget(maximum, debit, deadline=deadline) if deadline else Budget(maximum, debit)
    count_matched = bool(observed) and evidence["snapshot"]["records"] == len(observed)
    usable_list = list_is_usable(observed, evidence)
    # This collector artifact has no independent upstream end-of-list proof.
    changes = list_diff(base, observed, operation_deltas=fresh, requiredness=requiredness)
    if fresh:
        # This exact approved cleanup is detail-driven, even if no list field
        # changed. Never infer absence or an operation removal from the list.
        identity = seoul.DECLARATION["subject"]["portal_dataset_id"]
        if identity in (base.keys() & observed.keys()) and any(
            op.get("endpoint") in seoul.HISTORY_ENDPOINTS[1:] for op in base[identity].get("operations", [])
        ):
            changes.setdefault(identity, "changed")
    # Legacy local dry-run sample; unattended diagnostics use DetailRotation.
    if not fresh and usable_list:
        stable = (key for key in (observed.keys() & base.keys()) - changes.keys()
                  if raw(observed[key]).get("api_type") == "REST")
        day = int(proof["observed_at"][:10].replace("-", ""))  # deterministic across retries
        ranked = sorted(stable, key=lambda key: (raw(base[key]).get("updated_at") == raw(observed[key]).get("updated_at"),
                                                digest(f"{day}:{key}".encode())))
        changes.update(dict.fromkeys(ranked[:3], "periodic"))
    candidate, results, impacts = dict(base), {}, Counter()
    rotation = None
    rotation_error = None
    delta_attempted = 0
    if rotate:
        try:
            rotation = DetailRotation(root, proof, usable_list=usable_list)
        except (OSError, ValueError, KeyError, TypeError):
            rotation_error = "rotation_cursor_unavailable"
    prior_pending_since = _validated_pending_since(state.get("pending_since"))
    change_sigs = {
        identity: change_signature(identity, action, observed.get(identity), fresh=fresh)
        for identity, action in changes.items()
    }
    next_pending_since = {}
    if progress is not None:
        progress.update(counts=dict(Counter(changes.values())), per_id=results, started_requests=budget)
    for identity in sorted(
        changes,
        key=lambda k: (
            state["attempts"].get(k, 0),
            changes[k] != "periodic",
            prior_pending_since.get(k, {}).get("first_pending_at", "9999"),
            digest(k.encode()),
        ),
    ):
        action = changes[identity]
        absent = action == "possibly_removed"
        incoming = observed.get(identity)
        result = results[identity] = {"list_diff": action, "disposition": "retry_pending"}
        if not usable_list:
            result["reason"] = "incomplete_list"
            continue
        kind = raw(incoming or {}).get("api_type")
        if not absent and kind not in ({"REST", "LINK"} if fresh else {"REST"}):
            result.update(disposition="unsupported_coverage" if kind == "LINK" else "needs_review",
                          reason="unsupported_detail_kind")
            continue
        if identity in state["review"]:
            result.update(disposition="needs_review", reason=state["review"][identity], error=True)
            if kind == "LINK" and not absent and identity in diagnostics:
                result["link_hold_diagnostic"] = diagnostics[identity]
            continue
        fingerprint = detail_fingerprint(incoming, action, key["observation_id"], fresh=fresh)
        requests_before = budget.used
        aligned = None
        try:
            cache_key = (identity, fingerprint)
            record = details.get(cache_key)
            if record is None:
                if maximum is not None and budget.used >= maximum:
                    raise OutOfBudget
                budget.check_time()
                if budget.throttled:
                    raise Throttled
                state["attempts"][identity] = state["attempts"].get(identity, 0) + 1
                detail = fetch(identity, kind, absent, budget,
                               list_operations=operation_urls(incoming) if kind == "REST" else ())
                checked = dt.datetime.now(dt.timezone.utc)
                record_value = {"identity": identity, "fingerprint": fingerprint, "detail": detail,
                                "verified_at": checked.isoformat()}
                address = digest(encode(record_value))
                path = root / "details" / f"{address}.json"
                if path.exists():
                    if path.is_symlink() or path.read_bytes() != encode(record_value):
                        raise ValueError("cache_address_mismatch")
                else:
                    write(path, record_value)
                details[cache_key] = (detail, address, checked)
            else:
                detail, address, checked = record
                cache_hits += 1
            result.update(detail_sha256=address, verified_at=checked.isoformat(), detail_kind=detail["kind"])
            if absent:
                # Direct presence is conclusive for retention, never an absence-based inference.
                result.update(disposition="checked_retained" if detail["kind"] == "upstream_present" else "needs_review",
                              reason=detail["kind"])
                continue
            previous = base.get(identity)
            aligned = retain_list_omissions(previous, incoming, requiredness) if previous else incoming
            updated = apply_detail(previous, aligned, detail, result=result, declared_ids=declared_ids,
                                   owner_rows=candidate)
            check_requiredness(updated, requiredness)
            check_documented_operations(updated, pins)
            if fresh and previous and detail["kind"] == "rest" and "route_migration" not in result:
                # An unverified Swagger alias alone cannot rewrite canonical routes.
                if any(old.get("endpoint") != new.get("endpoint") or old.get("name") != new.get("name")
                       for old, new in zip(previous["operations"], updated["operations"])):
                    raise Unverified("operation_route_or_identity_change")
            candidate[identity] = updated
            result["consumer_impact"] = impact(base.get(identity), updated)
            impacts.update(result["consumer_impact"])
            result["disposition"] = "verified_unchanged" if updated == base.get(identity) else "verified_update"
        except Throttled:
            result["reason"] = budget.stop_reason or "upstream_throttled"
        except OutOfBudget:
            result["reason"] = budget.stop_reason or "request_budget"
        except Transient as exc:
            result.update(reason=str(exc), error=True)
        except Unverified as exc:
            reason = str(exc)
            result.update(disposition="needs_review", reason=reason, error=True)
            # Document pins may change independently of the cached probe and list.
            if record is None and reason != "operation_document_requires_review":
                state["review"][identity] = reason
                if kind == "LINK" and not absent and isinstance(exc, LinkHold) and exc.diagnostic is not None:
                    result["link_hold_diagnostic"] = diagnostics[identity] = exc.diagnostic
                save()
        finally:
            requests = budget.used - requests_before
            delta_attempted += bool(requests)
            if result.get("disposition") == "retry_pending":
                attempted = bool(requests > 0)
                result["attempted"] = attempted
                result["attempt_status"] = "attempted_failed" if attempted else "unattempted"
                prior_pending = prior_pending_since.get(identity)
                first_pending_at = proof["observed_at"]
                if (
                    prior_pending
                    and prior_pending.get("list_diff") == action
                    and prior_pending.get("change_sha256") == change_sigs[identity]
                    and prior_pending.get("first_pending_at") <= proof["observed_at"]
                ):
                    first_pending_at = prior_pending["first_pending_at"]
                result["first_pending_at"] = first_pending_at
                next_pending_since[identity] = {
                    "first_pending_at": first_pending_at,
                    "change_sha256": change_sigs[identity],
                    "list_diff": action,
                }
            # Cached details and old review dispositions are not fresh evaluations.
            if rotation is not None and not absent and requests:
                try:
                    # A throttled attempt is a classified failure, but its delta
                    # remains retryable under the existing promotion contract.
                    diagnostic = ({**result, "error": True} if result.get("reason") in
                                  {"upstream_throttled", "high_failure_rate"} else result)
                    # Match standalone rotation: a candidate can preserve canonical
                    # metadata even when the observed requiredness scope changed.
                    if aligned is not None:
                        try:
                            check_requiredness(aligned, requiredness)
                        except Unverified as exc:
                            diagnostic = {"disposition": "needs_review", "error": True, "reason": str(exc)}
                        except RecursionError:
                            diagnostic = {"disposition": "needs_review", "error": True,
                                          "reason": "detail_contract_invalid"}
                    rotation.record(identity, "delta", diagnostic, requests)
                except OSError:
                    rotation = None
                    rotation_error = "rotation_cursor_write_failed"
    state["pending_since"] = next_pending_since
    save()
    # Filter the next generation, never prune the currently readable one.
    addresses = {record[1] for record in details.values()}
    # Preserve canonical row ordering; new rows follow in deterministic ID order.
    order = [*base, *sorted(candidate.keys() - base.keys())] if fresh else sorted(candidate)
    rows = [candidate[key] for key in order]
    # Preserve canonical candidate formatting; expose it only with its evidence.
    payload = (json.dumps(rows, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode() if fresh else encode(rows)
    dispositions = Counter(item["disposition"] for item in results.values())
    pending = dispositions["retry_pending"]
    observed_at = dt.datetime.fromisoformat(proof["observed_at"])
    now_utc = dt.datetime.now(dt.timezone.utc)
    pending_items = [item for item in results.values() if item["disposition"] == "retry_pending"]
    pending_timestamps = []
    age_buckets = {"under_6h": 0, "6h_to_24h": 0, "over_24h": 0}
    pending_by_list_diff = Counter()
    pending_attempted = 0
    pending_unattempted = 0
    for item in pending_items:
        if item.get("attempted"):
            pending_attempted += 1
        else:
            pending_unattempted += 1
        pending_by_list_diff[item.get("list_diff", "unknown")] += 1
        ts_raw = item.get("first_pending_at") or proof["observed_at"]
        try:
            ts = dt.datetime.fromisoformat(ts_raw)
        except ValueError:
            ts = observed_at
        pending_timestamps.append((ts_raw, ts))
        age_sec = max(0.0, (now_utc - ts).total_seconds())
        if age_sec < 6 * 3600:
            age_buckets["under_6h"] += 1
        elif age_sec < 24 * 3600:
            age_buckets["6h_to_24h"] += 1
        else:
            age_buckets["over_24h"] += 1

    if pending_timestamps:
        oldest_first_pending_at, oldest_ts = min(pending_timestamps, key=lambda pair: pair[1])
        oldest_age = max(0, int((now_utc - oldest_ts).total_seconds()))
    else:
        oldest_first_pending_at, oldest_age = None, None

    transport_errors_by_class = dict(sorted(budget.transport_error_counts.items()))
    retry_pending_backlog = {
        "schema_version": "datapan.catalogue-retry-pending-backlog.v1",
        "total": pending,
        "attempted": pending_attempted,
        "unattempted": pending_unattempted,
        "oldest_first_pending_at": oldest_first_pending_at,
        "oldest_age_seconds": oldest_age,
        "by_list_diff": dict(sorted(pending_by_list_diff.items())),
        "age_buckets": age_buckets,
        "transport_errors_by_class": transport_errors_by_class,
    }
    report = {"status": "pending", "key": key,
              "observation": proof, "list_integrity": "count_matched" if count_matched else "count_mismatch",
              "list_completeness": "unknown" if usable_list else "incomplete",
              "dispositions": dict(dispositions), "oldest_retry_pending_age_seconds": oldest_age,
              "retry_pending_attempted": pending_attempted,
              "retry_pending_unattempted": pending_unattempted,
              "retry_pending_backlog": retry_pending_backlog,
              "transport_errors_by_class": transport_errors_by_class,
              "stable_not_revalidated": len(observed) - sum(kind != "possibly_removed" for kind in changes.values()),
              "candidate_sha256": digest(payload),
              "counts": dict(Counter(changes.values())), "pending": pending,
              "errors": sum(item.get("error", False) for item in results.values()),
              "errors_by_class": dict(Counter(item["reason"] for item in results.values() if item.get("error"))),
              "cache_hits": cache_hits, "wall_seconds": round(time.monotonic() - started, 2),
              "http_429": budget.throttles, "stop_reason": budget.stop_reason,
              "link_verified": sum(item.get("detail_kind") == "link" and item["disposition"].startswith("verified_")
                                   for item in results.values()),
              "requests_used": budget.used, "requests_total": state["requests"], "request_budget": maximum,
              "consumer_impact": dict(impacts), "per_id": results}
    if fresh:
        promotion_report(root, report, base, previous_report, payload=payload, addresses=addresses)
    else:
        atomic_output.publish_catalogue(root, {"candidate.registry.json": payload, "evidence.json": encode(report)},
                                        keep_details=addresses)
    if rotate:
        # Keep stable audit requests out of the promotion checkpoint while reusing
        # the deadline, per-host pacing and throttle history from its delta pass.
        budget.debit = lambda: None
        if budget.deadline is not None:
            budget.deadline -= rotation_reserve
        metrics = rotation_metrics(proof, budget.used, delta_attempted, report["wall_seconds"])
        if rotation is not None:
            try:
                metrics["promotion_freshness_limited"] = reserve_promotion_freshness(budget, results)
                diagnostics = rotate_details(rotation, base, observed, budget, fetch,
                                             declared_ids, metrics, requiredness=requiredness)
                write_rotation(root, diagnostics)
            except Exception as exc:
                # This auxiliary check cannot invalidate a successful delta patch.
                rotation_error = f"rotation_diagnostic_failed_{type(exc).__name__}"

        if rotation_error:
            print(f"catalogue-detail-rotation status=incomplete reason={rotation_error}")
    return report


def hold_class(reason, list_action):
    if list_action == "possibly_removed":
        return "Omitted dataset"
    if reason.startswith("catalog_identity_"):
        return "Listed identifier anomaly"
    if reason in {"incomplete_detail_verification", "detail_operations_not_fully_verified"}:
        return "Incomplete verification"
    if reason == "operation_parameter_contract_requires_review":
        return "Parameter contract"
    if reason in {"link_operation_identity_unmatched", "reviewed_seoul_link_identity_mismatch",
                  "reviewed_seoul_owner_set_mismatch", "reviewed_seoul_list_metadata_requires_review"}:
        return "Unmatched LINK contract"
    if reason == LINK_UNKNOWN_HOST:
        return "Unregistered LINK host"
    if reason == LINK_INVALID:
        return "Invalid LINK identity / URL"
    if reason in {"unsupported_displayed_request_address", "no_detail_operations", "unsupported_probe_target"}:
        return "Detail parser / address"
    if "tombstone" in reason or reason in {"upstream_missing", "listed_dataset_detail_missing"}:
        return "Deletion signal"
    if reason == "license_or_rights_change":
        return "License / rights"
    if reason.startswith("operation_") or reason.startswith("verified_operation_") or reason.startswith("link_operation_"):
        return "Operation identity / route"
    return "Unproven detail"


def promotion_report(root, report, baseline, previous_report=None, *, payload=None, addresses=None):
    holds = {}
    changed = set()
    for identity, item in report["per_id"].items():
        if item["disposition"] == "needs_review":
            holds.setdefault((hold_class(item["reason"], item["list_diff"]), item["reason"]), []).append(identity)
        elif item["disposition"] == "verified_update":
            changed.add(identity)
    if payload is None:
        payload = (root / "candidate.registry.json").read_bytes()
    candidate = rows_by_id(json.loads(payload))
    actual = {key for key, row in candidate.items() if row != baseline.get(key)}
    if baseline.keys() - candidate.keys() or actual != changed:
        raise ValueError("promotion_changed_unverified_rows")
    diff = {identity: {"before": digest(encode(baseline[identity])) if identity in baseline else None,
                       "after": digest(encode(candidate[identity])),
                       "detail": report["per_id"][identity]["detail_sha256"],
                       "verified_at": report["per_id"][identity]["verified_at"]} for identity in sorted(changed)}
    diff_bytes = encode(diff)
    prior = {key for key, item in (previous_report or {}).get("per_id", {}).items()
             if item["disposition"] == "retry_pending"}
    still_pending = {key for key, item in report["per_id"].items() if item["disposition"] == "retry_pending"}
    if previous_report and previous_report.get("key", {}).get("observation_id") == report["key"]["observation_id"]:
        report["pending_unchanged"] = bool(prior) and prior == still_pending
    report.update(promotion_rows=len(diff), promotion_diff_bytes=len(diff_bytes),
                  previous_pending=len(prior), drained_previous_pending=len((prior & report["per_id"].keys()) - still_pending),
                  holds_by_class=dict(Counter(hold_class(item["reason"], item["list_diff"]) for item in report["per_id"].values()
                                              if item["disposition"] == "needs_review")))
    promoted = Counter(report["per_id"][key]["list_diff"] for key in diff)
    report["promotion_counts"] = {"added": promoted["added"], "changed": promoted["changed"],
                                  "verified": len(diff), "holds": sum(map(len, holds.values())),
                                  "pending": report["pending"]}
    table = ["| Class | Reason | Count | Example dataset IDs | Action |",
             "|---|---|---:|---|---|"]
    for (group, reason), ids in sorted(holds.items()):
        table.append(f"| {group} | `{reason}` | {len(ids)} | {', '.join(sorted(ids)[:5])} | Retain last-good |")
    migrations = [identity for identity in sorted(changed) if "route_migration" in report["per_id"][identity]]
    if migrations:
        # The audit PR embeds this summary; keep full URLs in evidence.json so
        # a large batch of long routes cannot exceed GitHub's PR body limit.
        ids = ", ".join(migrations)
        table.extend(["", f"### Verified route migrations ({len(migrations)})", "",
                      ids if len(ids) <= 8000 else ids[:8000].rsplit(", ", 1)[0] + ", …",
                      "", "Full before/after routes: `evidence.json` (`per_id.*.route_migration`)."])
    convergences = [(identity, report["per_id"][identity]["link_convergence"])
                    for identity in sorted(changed) if "link_convergence" in report["per_id"][identity]]
    if convergences:
        removed = sum(len(item["before"]) - len(item["after"]) for _, item in convergences)
        table.extend(["", f"### Verified LINK convergences ({len(convergences)})", "",
                      f"Removed {removed} stale operation entries.", "",
                      "| Dataset ID | Before (operations) | After (operations) | Collector URL |",
                      "|---|---:|---:|---|"])
        for identity, item in convergences[:200]:
            collector_url = "absent" if item["collector_url_absent"] else "matched"
            table.append(f"| {identity} | {len(item['before'])} | {len(item['after'])} | {collector_url} |")
        if len(convergences) > 200:
            table.extend(["", f"Showing 200 of {len(convergences)} convergences."])
        table.extend(["", "Full before/after URLs: `evidence.json` (`per_id.*.link_convergence`)."])
    atomic_output.publish_catalogue(root, {
        "candidate.registry.json": payload, "promotion-diff.json": diff_bytes,
        "holds.md": ("\n".join(table) + "\n").encode(), "evidence.json": encode(report),
    }, keep_details=addresses)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository")
    parser.add_argument("--default-branch")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--validate-rotation-cursor", type=Path)
    parser.add_argument("--budget", type=int, choices=range(0, 361), metavar="0..360", help="Optional local dry slice; unattended runs are time-bounded only")
    parser.add_argument("--dry-promotion", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rotate-details", action="store_true", help="Add keyless diagnostics after promotion deltas")
    mode.add_argument("--rotation-only", action="store_true", help="Observe keyless DETAIL without a release candidate")
    parser.add_argument("--previous-report", type=Path)
    args = parser.parse_args()
    if args.validate_rotation_cursor:
        path = args.validate_rotation_cursor
        if path.name != ROTATION_CURSOR or not path.is_file() or path.is_symlink():
            return 1
        try:
            DetailRotation(path.parent, {"observation_id": "", "observed_at": "1970-01-01T00:00:00Z"},
                           usable_list=False)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return 1
        return 0
    if not (args.repository and args.default_branch and args.output):
        parser.error("--repository, --default-branch and --output are required")
    if args.rotate_details and not args.dry_promotion:
        parser.error("--rotate-details requires --dry-promotion")
    if args.rotation_only and args.dry_promotion:
        parser.error("--rotation-only cannot be combined with --dry-promotion")
    # Outputs must never be placed in the canonical data directory.
    if args.output.resolve().is_relative_to(CANONICAL.parent.resolve()):
        parser.error("output cannot be inside the data directory")
    args.output.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    report = {"status": "failed", "counts": {}, "dispositions": {}, "pending": 0,
              "errors": 0, "requests_used": 0, "http_429": 0}
    progress = {}
    stage = "materialize_inputs"
    try:
        manifest = json.loads(Path("manifest.json").read_bytes())
        (asset,) = [item for item in manifest["artifacts"] if item["path"] == CANONICAL.as_posix()]
        base = CANONICAL.read_bytes()
        base_digest = digest(base)
        if base_digest != asset["sha256"] or len(base) != asset["bytes"]:
            raise ValueError("canonical_digest_mismatch")
        baseline = rows_by_id(json.loads(base))
        del base
        requiredness = load_proof()
        for row in baseline.values():
            validate_dataset(row, requiredness)
        if requiredness.keys() - baseline.keys():
            raise ValueError("requiredness_catalogue_dataset_missing")
        stage = "admit_observation"
        collector_run = None if args.rotation_only else os.environ.get("COLLECTOR_RUN_ID")
        observed, evidence, proof = latest_observation(args.repository, args.default_branch, collector_run)
        if args.dry_promotion or args.rotation_only:
            deadline = time.monotonic() + DETAIL_WINDOW_SECONDS
            if args.rotation_only:
                deadline -= OUTPUT_RESERVE_SECONDS
            hosts = importlib.import_module("generate-batch-link-detail-registry-patches").registered_hosts(
                json.loads(Path("data/provider-index.json").read_bytes()))
            stage = "verify_details"
            observed = rows_by_id(repair_unicode(observed))
            fetch = partial(fetch_detail, link_hosts=hosts)
            if args.rotation_only:
                stage = "rotate_details"
                usable_list = list_is_usable(observed, evidence)
                rotation = DetailRotation(args.output, proof, usable_list=usable_list)
                budget = Budget(args.budget, lambda: None, deadline=deadline)
                write_rotation(args.output, rotate_details(rotation, baseline, observed, budget,
                                                           fetch, declared_portal_dataset_ids(), rotation_metrics(proof),
                                                           requiredness=requiredness))
                return 0
            report = reconcile(args.output, baseline, observed, evidence, proof, base_digest,
                               args.budget, fetch, fresh=True, link_hosts=hosts,
                               deadline=deadline, progress=progress, rotate=args.rotate_details,
                               rotation_reserve=OUTPUT_RESERVE_SECONDS, requiredness=requiredness,
                               previous_report=json.loads(args.previous_report.read_bytes()) if args.previous_report else None)
        else:
            report = reconcile(args.output, baseline, rows_by_id(observed), evidence, proof, base_digest,
                               180 if args.budget is None else args.budget, progress=progress,
                               requiredness=requiredness)
    except (ValueError, OSError, KeyError, RecursionError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        # Exception texts may contain upstream response data or untrusted paths.
        reason = str(exc)
        if not re.fullmatch(r"[a-z][a-z0-9_]{2,100}", reason):
            reason = type(exc).__name__
        report.update(progress)
        report.update(status="failed", reason=f"{stage}:{reason}", error_type=type(exc).__name__,
                      wall_seconds=round(time.monotonic() - started, 2))
        if "started_requests" in progress:
            report["requests_used"] = progress["started_requests"].used
            report["http_429"] = progress["started_requests"].throttles
        report.pop("started_requests", None)
        results = report.get("per_id", {})
        if stage == "verify_details" and "counts" in progress:
            report["dispositions"] = dict(Counter(item["disposition"] for item in results.values()))
            report["pending"] = sum(report["counts"].values()) - len(results) + report["dispositions"].get("retry_pending", 0)
            report["errors"] = sum(item.get("error", False) for item in results.values())
        print(f"Catalogue reconciliation failed [{report['reason']}]", flush=True)
        # A failure is a standalone diagnostic only before the first generation.
        # Serialize the existence check with the directory exchange.
        with atomic_output.locked_directory(args.output.parent):
            if not (args.output / "evidence.json").exists() and not args.output.samefile(args.output.parent):
                atomic_output.atomic_write(args.output / "evidence.json", encode(report))
    counts = report.get("counts", {})
    zero = 0
    line = (f"catalogue-shadow status={report['status']} added={counts.get('added', zero)} "
            f"changed={counts.get('changed', zero)} possibly_removed={counts.get('possibly_removed', zero)} "
            f"pending={report.get('pending', 0)} "
            f"needs_review={report.get('dispositions', {}).get('needs_review', zero)} "
            f"unsupported_coverage={report.get('dispositions', {}).get('unsupported_coverage', zero)} "
            f"checked_retained={report.get('dispositions', {}).get('checked_retained', zero)} "
            f"oldest_pending_age_s={report.get('oldest_retry_pending_age_seconds', '-')} errors={report.get('errors', 0)} "
            f"requests={report.get('requests_used', 0)}")
    print(line)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        summary_fields = {key: value for key, value in report.items() if key != "per_id"}
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write(f"## Shadow catalogue (verified candidate, not yet landed)\n\n`{line}`\n\n```json\n"
                         f"{json.dumps(summary_fields, indent=2, sort_keys=True)}\n```\n")
            if report["status"] != "failed" and (args.output / "holds.md").exists():
                output.write("\n" + (args.output / "holds.md").read_text(encoding="utf-8"))
    return int("reason" in report)


if __name__ == "__main__":
    raise SystemExit(main())
