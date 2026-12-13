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

from catalogue_shadow_detail import (
    LINK_INVALID, LINK_UNKNOWN_HOST, Budget, LinkHold, OutOfBudget, Throttled, Transient, Unverified,
    fetch_detail, gateway_https, link_hold_diagnostic, probe_url_allowed, validate_link_url,
)
from catalogue_shadow_input import latest_observation
from official_request_requiredness import load_proof, retain_list_omissions, validate_dataset

import seoul_oa109_operation_declaration as seoul

POLICY = "catalogue-reconcile-v9"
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
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(encode(value))
    tmp.replace(path)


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


def checkpoint(root, key, *, carry_attempts=False):
    attempts, review, diagnostics = {}, {}, {}
    path = root / "checkpoint.json"
    if path.exists():
        old = json.loads(path.read_bytes())
        if old["key"] == key:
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
            # do not reuse old dispositions or freshness evidence.
            attempts = old["attempts"]
            if old["key"].get("observation_id") == key["observation_id"]:
                review = old["review"]
                diagnostics = old.get("link_hold_diagnostics", {})
        path.replace(root / "previous-checkpoint.json")
    state = {"key": key, "requests": 0, "attempts": attempts, "review": review}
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


def reconcile(root, base, observed, evidence, proof, base_digest, maximum, fetch=fetch_detail, *,
              fresh=False, link_hosts=frozenset(), deadline=None, progress=None, requiredness=None):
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
    collection = evidence["collection"]
    count_matched = bool(observed) and evidence["snapshot"]["records"] == len(observed)
    usable_list = count_matched and collection.get("complete") is not False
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
    # A rotating small sample covers some detail-only changes without trusting list timestamps.
    stable = sorted(key for key in (observed.keys() & base.keys()) - changes.keys()
                    if raw(observed[key]).get("api_type") == "REST")
    if not fresh and usable_list and stable:
        day = int(proof["observed_at"][:10].replace("-", ""))  # deterministic across retries
        ranked = sorted(stable, key=lambda key: (raw(base[key]).get("updated_at") == raw(observed[key]).get("updated_at"),
                                                digest(f"{day}:{key}".encode())))
        changes.update(dict.fromkeys(ranked[:3], "periodic"))
    candidate, results, impacts = dict(base), {}, Counter()
    if progress is not None:
        progress.update(counts=dict(Counter(changes.values())), per_id=results, started_requests=budget)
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
                write(root / "details" / f"{address}.json", record_value)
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
            try:
                validate_dataset(updated, requiredness)
            except (KeyError, TypeError, ValueError):
                raise Unverified("official_requiredness_scope_requires_review") from None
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
            if record is None:  # Keep queue dispositions in the checkpoint, not the detail cache.
                state["review"][identity] = reason
                if kind == "LINK" and not absent and isinstance(exc, LinkHold) and exc.diagnostic is not None:
                    result["link_hold_diagnostic"] = diagnostics[identity] = exc.diagnostic
                save()
    save()
    # Prior workflow artifacts retain their original cache; ship only unexpired verified records.
    addresses = {record[1] for record in details.values()}
    for path in (root / "details").glob("*.json"):
        if path.stem not in addresses:
            path.unlink()
    # Preserve canonical row ordering; new rows follow in deterministic ID order.
    order = [*base, *sorted(candidate.keys() - base.keys())] if fresh else sorted(candidate)
    rows = [candidate[key] for key in order]
    if fresh:
        # Match the tracked canonical format so the LFS candidate does not
        # obtain a new object ID solely from a whitespace rewrite.
        with (root / "candidate.registry.json.tmp").open("w", encoding="utf-8") as output:
            json.dump(rows, output, ensure_ascii=False, indent=2, sort_keys=True)
            output.write("\n")
        (root / "candidate.registry.json.tmp").replace(root / "candidate.registry.json")
    else:
        write(root / "candidate.registry.json", rows)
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
              "cache_hits": cache_hits, "wall_seconds": round(time.monotonic() - started, 2),
              "http_429": budget.throttles, "stop_reason": budget.stop_reason,
              "link_verified": sum(item.get("detail_kind") == "link" and item["disposition"].startswith("verified_")
                                   for item in results.values()),
              "requests_used": budget.used, "requests_total": state["requests"], "request_budget": maximum,
              "consumer_impact": dict(impacts), "per_id": results}
    write(root / "evidence.json", report)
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


def promotion_report(root, report, baseline, previous_report=None):
    holds = {}
    changed = set()
    for identity, item in report["per_id"].items():
        if item["disposition"] == "needs_review":
            holds.setdefault((hold_class(item["reason"], item["list_diff"]), item["reason"]), []).append(identity)
        elif item["disposition"] == "verified_update":
            changed.add(identity)
    candidate = rows_by_id(json.loads((root / "candidate.registry.json").read_bytes()))
    actual = {key for key, row in candidate.items() if row != baseline.get(key)}
    if baseline.keys() - candidate.keys() or actual != changed:
        raise ValueError("promotion_changed_unverified_rows")
    diff = {identity: {"before": digest(encode(baseline[identity])) if identity in baseline else None,
                       "after": digest(encode(candidate[identity])),
                       "detail": report["per_id"][identity]["detail_sha256"],
                       "verified_at": report["per_id"][identity]["verified_at"]} for identity in sorted(changed)}
    write(root / "promotion-diff.json", diff)
    prior = {key for key, item in (previous_report or {}).get("per_id", {}).items()
             if item["disposition"] == "retry_pending"}
    still_pending = {key for key, item in report["per_id"].items() if item["disposition"] == "retry_pending"}
    if previous_report and previous_report.get("key", {}).get("observation_id") == report["key"]["observation_id"]:
        report["pending_unchanged"] = bool(prior) and prior == still_pending
    report.update(promotion_rows=len(diff), promotion_diff_bytes=(root / "promotion-diff.json").stat().st_size,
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
    (root / "holds.md").write_text("\n".join(table) + "\n", encoding="utf-8")
    write(root / "evidence.json", report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--default-branch", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--budget", type=int, choices=range(0, 361), metavar="0..360", help="Optional local dry slice; unattended runs are time-bounded only")
    parser.add_argument("--dry-promotion", action="store_true")
    parser.add_argument("--previous-report", type=Path)
    args = parser.parse_args()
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
        observed, evidence, proof = latest_observation(args.repository, args.default_branch, os.environ.get("COLLECTOR_RUN_ID"))
        if args.dry_promotion:
            deadline = time.monotonic() + 3600
            hosts = importlib.import_module("generate-batch-link-detail-registry-patches").registered_hosts(
                json.loads(Path("data/provider-index.json").read_bytes()))
            stage = "verify_details"
            report = reconcile(args.output, baseline, rows_by_id(repair_unicode(observed)), evidence, proof, base_digest,
                               args.budget, partial(fetch_detail, link_hosts=hosts), fresh=True, link_hosts=hosts,
                               deadline=deadline, progress=progress, requiredness=requiredness)
            stage = "assemble_promotion_diff"
            previous = json.loads(args.previous_report.read_bytes()) if args.previous_report else None
            promotion_report(args.output, report, baseline, previous)
        else:
            report = reconcile(args.output, baseline, rows_by_id(observed), evidence, proof, base_digest,
                               180 if args.budget is None else args.budget, progress=progress,
                               requiredness=requiredness)
    except (ValueError, OSError, KeyError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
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
        write(args.output / "evidence.json", report)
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
            if (args.output / "holds.md").exists():
                output.write("\n" + (args.output / "holds.md").read_text(encoding="utf-8"))
    return int("reason" in report)


if __name__ == "__main__":
    raise SystemExit(main())
