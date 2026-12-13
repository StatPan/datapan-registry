#!/usr/bin/env python3
"""Replay the bounded LINK discovery snapshot, without fetching any URL."""

import argparse
from datetime import datetime
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, unquote, urlsplit
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "contracts/link-discovery-candidates/catalogue-shadow-49046462731-1.json"
SCHEMA = "datapan.link-discovery-candidates.v1"
REPOSITORY = "StatPan/datapan-registry"
SHADOW_RUN = 49046462731
SHADOW_ATTEMPT = 1
REASON = "link_operation_identity_unmatched"
NONZERO = "15139450"
OVERLAPS = frozenset({"15020966", "15057755", "15059313", "15060346", "15060348"})
CATALOGUE = "https://www.data.go.kr/catalog/{}/openapi.json"
RESOLVER = "https://www.data.go.kr/tcs/dss/selectApiLinkUrl.do?publicDataPk={}"
CURRENT_REGISTRY = ROOT / "data/data-go-kr.registry.json"
PROVIDER_INDEX = ROOT / "data/provider-index.json"

# Only the public routing controls reviewed for this snapshot. Empty controls
# are permitted where the source page emitted them. No arbitrary search values.
PUBLIC_QUERY = {
    "data.mafra.go.kr": {
        "data_id": r"[0-9]{20}", "service_ty": "", "filter_ty": "G", "sort_id": "regist_dt",
        "s_data_nm": "", "cl_code": "", "instt_id": "", "shareYn": "",
    },
    "www.gwangjin.go.kr": {"viewType": "CONTBODY", "bbsId": r"B0[12]"},
    "www.culture.go.kr": {"id": r"[0-9]{3}", "category": "[BC]", "gubun": "A"},
    "its.go.kr": {"service": "disaster"},
    "www.khug.or.kr": {"mode": "S", "currentPage": "1", "articleId": r"[0-9]{5}"},
    "data.gg.go.kr": {"infId": r"[0-9A-F]{28}", "infSeq": "3"},
    "www.nongsaro.go.kr": {
        "menuId": "PS65428", "pageIndex": "1", "pageSize": "", "sLclasCode": "",
        "sText": "농약안전사용지침 검색|생활",
    },
    "www.seogwipo.go.kr": {"act": "view", "seq": r"[0-9]{9}"},
}


class InvalidSnapshot(ValueError):
    """Safe diagnostics: never echo an untrusted URL or JSON payload."""


def require(condition, code):
    if not condition:
        raise InvalidSnapshot(code)


def sha256(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def dataset_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9]+", value) is not None


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_json_field")
        result[key] = value
    return result


def check_digest(data, label, expected_sha):
    require(sha256(expected_sha) and hashlib.sha256(data).hexdigest() == expected_sha,
            f"{label}_sha256_mismatch")


def decode_json(data, label, expected_sha=None):
    if expected_sha is not None:
        check_digest(data, label, expected_sha)
    return json.loads(data, object_pairs_hook=unique_fields)


def read_json(path, label, expected_sha=None):
    return decode_json(path.read_bytes(), label, expected_sha)


def fields(value, expected, code):
    require(isinstance(value, dict) and value.keys() == set(expected.split()), code)


def public_url(value, hosts):
    require(isinstance(value, str) and re.fullmatch(r"[!-~]{1,1024}", value), "link_url_invalid")
    parts = urlsplit(value)
    require(parts.scheme in {"http", "https"} and parts.hostname in hosts
            and parts.hostname not in {"data.go.kr", "www.data.go.kr", "localhost"}
            and parts.netloc == parts.hostname, "link_host_invalid")
    require("#" not in value and "\\" not in value and re.fullmatch(r"/[A-Za-z0-9._/-]+", parts.path)
            and not {".", ".."}.intersection(parts.path.split("/")), "link_url_invalid")
    pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, errors="strict")
    allowed = PUBLIC_QUERY.get(parts.hostname, {})
    require(len({k for k, _ in pairs}) == len(pairs) and all(
        k in allowed and re.fullmatch(allowed[k], v) for k, v in pairs
    ), "link_query_not_public")
    return overlap_key(value)


def overlap_key(value):
    """Conservative HTTP(S) collision key; never used as a lookup or alias."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parts = urlsplit(value.strip())
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            return None
        port = parts.port
        if (parts.scheme, port) in {("http", 80), ("https", 443)}:
            port = None
        query = tuple(sorted((k, v) for k, v in parse_qsl(parts.query) if v))
        # Decode only unreserved path characters (not e.g. encoded slashes).
        path = re.sub(r"%[0-9a-fA-F]{2}", lambda m: unquote(m[0]) if re.fullmatch(
            r"[A-Za-z0-9._~-]", unquote(m[0])) else m[0].upper(), parts.path)
        return parts.hostname.rstrip("."), port, path.rstrip("/") or "/", query
    except ValueError:
        return None


def registry_index(rows, identities, targets):
    """Project metadata only for the bounded IDs and competing URLs."""
    require(isinstance(rows, list), "registry_not_array")
    selected, overlaps, seen = {}, set(), set()
    for row in rows:
        identity = row["id"]
        require(dataset_id(identity) and identity not in seen, "registry_invalid_or_duplicate_id")
        seen.add(identity)
        operations = row["operations"]
        require(isinstance(operations, list), "registry_operations_not_array")
        if identity in identities:
            selected[identity] = row
        if not targets:
            continue
        raw = row["source"]["raw"]
        for entry in (row, *operations):
            entry_source = entry.get("source", {})
            entry_raw = entry_source.get("raw", {})
            urls = (entry.get("endpoint"), entry_source.get("url"), entry_raw.get("meta_url"),
                    entry_raw.get("end_point_url"), entry_raw.get("operation_url"))
            for url in urls:
                if (key := overlap_key(url)) in targets:
                    overlaps.add(key)
        # The same subject's documentation is not an executable declaration;
        # a different subject documenting the target still counts as overlap.
        if (key := overlap_key(raw.get("guide_url"))) in targets and targets[key] != identity:
            overlaps.add(key)
    return selected, overlaps


def check_subject(subject, identity):
    source = subject["source"]
    raw = source["raw"]
    require((subject.get("provider"), source.get("system"), raw.get("api_type"),
             raw.get("list_id"), source.get("url")) ==
            ("data.go.kr", "data.go.kr", "LINK", identity, CATALOGUE.format(identity)),
            "source_dataset_identity_mismatch")
    org = raw.get("org_nm")
    require(isinstance(org, str) and bool(org.strip()) and org == subject.get("organization"),
            "source_organization_mismatch")
    require(subject["operations"] == [] and raw.get("is_deleted") == raw.get("is_list_deleted") == "N",
            "source_not_zero_operation_link")
    return org, raw.get("org_cd")


def check_producer(producer, evidence):
    fields(producer, "repository workflow run_id run_attempt artifact_name evidence_sha256 "
           "candidate_registry_sha256 source_baseline_sha256 observation", "producer_fields_invalid")
    require((producer["repository"], producer["workflow"], producer["run_id"], producer["run_attempt"],
             producer["artifact_name"]) == (REPOSITORY, "catalogue-reconcile-shadow.yml", SHADOW_RUN,
                                             SHADOW_ATTEMPT, f"catalogue-shadow-{SHADOW_RUN}-{SHADOW_ATTEMPT}"),
            "producer_run_mismatch")
    obs = evidence["observation"]
    expected = {k: obs[k] for k in ("repository", "producer_run_id", "run_attempt", "head_sha", "observation_id",
                                   "artifact_id", "list_sha256", "archive_sha256", "refresh_evidence_sha256",
                                   "observed_at")}
    require(producer["observation"] == expected and obs["repository"] == REPOSITORY
            and dataset_id(obs["artifact_id"])
            and obs["observation_id"] == evidence["key"]["observation_id"]
            and obs["archive_sha256"] == obs["artifact_digest_sha256"]
            and re.fullmatch(r"[0-9a-f]{40}", obs["head_sha"])
            and all(sha256(obs[k]) for k in ("observation_id", "list_sha256", "archive_sha256", "refresh_evidence_sha256")),
            "collector_observation_mismatch")
    require(sha256(producer["source_baseline_sha256"])
            and producer["source_baseline_sha256"] == evidence["key"]["canonical_sha256"]
            and producer["candidate_registry_sha256"] == evidence["candidate_sha256"], "registry_commitment_mismatch")


def read_collector(archive, observation):
    # Hash the same bytes that are opened, then read only the named members in memory.
    data = archive.read_bytes()
    check_digest(data, "collector_archive", observation["archive_sha256"])
    snapshot_name = "candidate.registry.json"
    evidence_name = "upstream-refresh-evidence.json"
    with ZipFile(BytesIO(data)) as bundle:
        names = bundle.namelist()
        require(names.count(snapshot_name) == names.count(evidence_name) == 1, "collector_members_invalid")
        snapshot = bundle.read(snapshot_name)
        refresh = decode_json(bundle.read(evidence_name), "collector_refresh_evidence",
                              observation["refresh_evidence_sha256"])
    require(refresh["observed_at"] == observation["observed_at"]
            and refresh["snapshot"]["sha256"] == observation["list_sha256"]
            and refresh["snapshot"]["bytes"] == len(snapshot), "collector_snapshot_commitment_mismatch")
    return decode_json(snapshot, "collector_snapshot", observation["list_sha256"])


def read_detail(shadow, identity, held):
    address = held["detail_sha256"]
    require(sha256(address), "detail_address_invalid")
    record = read_json(shadow / "details" / f"{address}.json", "detail", address)
    fields(record, "detail fingerprint identity verified_at", "detail_record_invalid")
    detail = record["detail"]
    fields(detail, "kind urls resolver_sha256 catalog_sha256 page_sha256", "link_detail_fields_invalid")
    checked = datetime.fromisoformat(record["verified_at"])
    require(record["identity"] == identity and record["verified_at"] == held["verified_at"]
            and checked.utcoffset() is not None and sha256(record["fingerprint"]), "detail_identity_or_time_mismatch")
    require(held["disposition"] == "needs_review" and held["error"] is True
            and held["list_diff"] in {"changed", "added"} and held["detail_kind"] == detail["kind"] == "link"
            and all(sha256(detail[k]) for k in ("catalog_sha256", "page_sha256", "resolver_sha256"))
            and isinstance(detail["urls"], list) and len(detail["urls"]) == 1,
            "dataset_bound_link_resolver_required")
    return checked, detail


def validate(contract, shadow, registry, hosts, *, collector_archive, registry_sha=None):
    fields(contract, "schema_version producer excluded candidates", "contract_fields_invalid")
    require(contract["schema_version"] == SCHEMA, "contract_schema_invalid")
    producer = contract["producer"]
    require(sha256(producer["evidence_sha256"]) and sha256(producer["candidate_registry_sha256"]),
            "producer_digest_invalid")
    evidence = read_json(shadow / "evidence.json", "evidence", producer["evidence_sha256"])
    check_producer(producer, evidence)
    excluded = {NONZERO: "existing_operation", **dict.fromkeys(OVERLAPS, "registry_url_overlap")}
    require(contract["excluded"] == excluded, "exclusions_mismatch")
    holds = {k: v for k, v in evidence["per_id"].items() if v.get("reason") == REASON}
    rows = contract["candidates"]
    require(isinstance(rows, list), "candidate_list_invalid")
    ids = [r["dataset_id"] for r in rows]
    require(all(map(dataset_id, ids)) and len(ids) == 26 and ids == sorted(set(holds) - excluded.keys())
            and excluded.keys() <= holds.keys(), "approved_candidate_set_mismatch")
    targets, checked_details = {}, {}
    observed = datetime.fromisoformat(producer["observation"]["observed_at"])
    require(observed.utcoffset() is not None, "collector_observation_time_invalid")
    for row in rows:
        identity = row["dataset_id"]
        fields(row, "dataset_id catalogue_url organization organization_code resolver_url verified_at detail_sha256 "
               "catalog_sha256 page_sha256 resolver_sha256 discovery_url", "candidate_fields_invalid")
        held = holds[identity]
        checked, detail = read_detail(shadow, identity, held)
        require(checked >= observed and row["verified_at"] == held["verified_at"]
                and row["detail_sha256"] == held["detail_sha256"]
                and all(row[k] == detail[k] for k in ("catalog_sha256", "page_sha256", "resolver_sha256"))
                and row["catalogue_url"] == CATALOGUE.format(identity)
                and row["resolver_url"] == RESOLVER.format(identity)
                and detail["urls"] == [row["discovery_url"]], "candidate_evidence_mismatch")
        key = public_url(row["discovery_url"], hosts)
        require(key not in targets, "candidate_url_overlap")
        targets[key] = identity
        checked_details[identity] = held["list_diff"]
    excluded_targets = {}
    for identity in sorted(OVERLAPS):
        _, detail = read_detail(shadow, identity, holds[identity])
        key = overlap_key(detail["urls"][0])
        require(key is not None and key not in targets and key not in excluded_targets, "excluded_link_overlap_invalid")
        excluded_targets[key] = identity
    shadow_rows, collisions = registry_index(
        read_json(shadow / "candidate.registry.json", "candidate_registry", producer["candidate_registry_sha256"]),
        holds, targets | excluded_targets,
    )
    require(collisions == excluded_targets.keys(), "shadow_registry_url_overlap_or_exclusion_mismatch")
    require(NONZERO in shadow_rows and bool(shadow_rows[NONZERO]["operations"]), "excluded_operation_missing")
    collector_rows, _ = registry_index(read_collector(collector_archive, producer["observation"]), set(ids), {})
    for row in rows:
        identity = row["dataset_id"]
        require(identity in collector_rows, "collector_source_subject_missing")
        org, code = check_subject(collector_rows[identity], identity)
        require(isinstance(code, str) and bool(code.strip())
                and (row["organization"], row["organization_code"]) == (org, code),
                "collector_organization_mismatch")
        if checked_details[identity] == "added":
            require(identity not in shadow_rows, "shadow_added_subject_present")
        else:
            require(identity in shadow_rows and (org, code) == check_subject(shadow_rows[identity], identity),
                    "source_organization_mismatch")
    current_rows, collisions = registry_index(read_json(registry, "source_registry", registry_sha), holds, targets)
    require(not collisions, "source_registry_url_overlap")
    for identity in ids:
        if identity in current_rows:
            check_subject(current_rows[identity], identity)
        else:
            require(holds[identity]["list_diff"] == "added", "current_source_subject_missing")
    return len(ids)


def manifest_digest(assets, path):
    digest, = (item["sha256"] for item in assets if item["path"] == path.relative_to(ROOT).as_posix())
    require(sha256(digest), "manifest_digest_invalid")
    return digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shadow-dir", type=Path, required=True, help="local, extracted shadow evidence directory")
    parser.add_argument("--collector-archive", type=Path, required=True, help="local, original collector artifact ZIP")
    args = parser.parse_args()
    try:
        assets = read_json(ROOT / "manifest.json", "manifest")["artifacts"]
        index = read_json(PROVIDER_INDEX, "provider_index", manifest_digest(assets, PROVIDER_INDEX))
        hosts = {host.strip().lower() for adapter in index["adapters"] for host in adapter.get("hosts", [])}
        count = validate(read_json(CONTRACT, "contract"), args.shadow_dir, CURRENT_REGISTRY, hosts,
                         collector_archive=args.collector_archive, registry_sha=manifest_digest(assets, CURRENT_REGISTRY))
    except InvalidSnapshot as exc:
        parser.exit(1, f"LINK discovery snapshot rejected: {exc}\n")
    except (OSError, KeyError, ValueError, TypeError, AttributeError, IndexError, RecursionError, BadZipFile):
        parser.exit(1, "LINK discovery snapshot rejected: missing or malformed local input\n")
    print(f"Verified {count} offline LINK discovery candidates (shadow run {SHADOW_RUN}, attempt {SHADOW_ATTEMPT}).")


if __name__ == "__main__":
    main()
