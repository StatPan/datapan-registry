#!/usr/bin/env python3
"""Build, import, validate, and deterministically package Datapan Unified API Specs (v1)."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import pathlib
import re
import sys
import tarfile
import urllib.parse
from collections import defaultdict
from datetime import datetime
from typing import Any

import jsonschema

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from rights_snapshot import (
    check_endpoint, check_portal, check_time, load_registry, load_unique_json, operation_name,
    parameter_index, registry_index, required_id, restrict_expiry, unique_index, validate_source_identities, validated_rights,
)
from source_legal_clearance import (  # noqa: E402
    DEFAULT_CLEARANCE_PATH,
    UNSET as CLEARANCE_UNSET,
    canonicalize_source_id,
    classify_distribution_policy as evaluate_distribution_policy,
)


ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC_SCHEMA_VERSION = "datapan.api-spec.v1"
INDEX_SCHEMA_VERSION = "datapan.api-spec-index.v1"
DEFAULT_SPEC_SCHEMA = ROOT / "schemas/datapan.api-spec.v1.schema.json"
DEFAULT_INDEX_SCHEMA = ROOT / "schemas/datapan.api-spec-index.v1.schema.json"
DEFAULT_SPECS_DIR = ROOT / "specs/v1"
DEFAULT_MANIFEST = ROOT / "manifest.json"
DEFAULT_OPERATION_MANIFEST = ROOT / "reports/data-go-kr/operation-manifest.json"
DEFAULT_DATA_GO_KR_REGISTRY = ROOT / "data/data-go-kr.registry.json"
DEFAULT_CLEARANCE = DEFAULT_CLEARANCE_PATH

ASSEMBLY_DIALECT: dict[str, Any] = {
    "auth": {"kind": "api_key", "param_name": "KEY", "location": "query"},
    "pagination": {
        "kind": "page",
        "page_param": "pIndex",
        "size_param": "pSize",
        "default_size": 100,
        "max_size": 1000,
    },
    "response": {
        "formats": ["json", "xml"],
        "default_format": "json",
        "format_param": "Type",
        "envelope_kind": "assembly_head_row",
    },
}

LAW_DIALECT: dict[str, Any] = {
    "auth": {"kind": "oc_id", "param_name": "OC", "location": "query"},
    "pagination": {
        "kind": "page",
        "page_param": "page",
        "size_param": "display",
        "default_size": 20,
        "max_size": 100,
    },
    "response": {
        "formats": ["xml", "json", "html"],
        "default_format": "xml",
        "format_param": "type",
        "envelope_kind": "law_root_key",
    },
}

DATA_GO_KR_DIALECT: dict[str, Any] = {
    "auth": {"kind": "service_key", "param_name": "serviceKey", "location": "query"},
    "pagination": {
        "kind": "page",
        "page_param": "pageNo",
        "size_param": "numOfRows",
        "default_size": 10,
        "max_size": 1000,
    },
    "response": {
        "formats": ["json", "xml"],
        "default_format": "json",
        "format_param": "resultType",
        "envelope_kind": "data_go_kr_body",
    },
}

ASSEMBLY_MANAGED_PARAMS = frozenset({"key", "type", "pindex", "psize"})
LAW_MANAGED_PARAMS = frozenset({"oc", "type", "page", "display", "target"})
DATA_GO_KR_MANAGED_PARAMS = frozenset({"servicekey", "resulttype", "datatype", "_type", "pageno", "numofrows"})


def _load_json(path: pathlib.Path) -> Any:
    return load_unique_json(path)


def _pretty_json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _compact_json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=False).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _default_generated_at(manifest_path: pathlib.Path) -> str:
    if manifest_path.exists():
        data = _load_json(manifest_path)
        if isinstance(data, dict):
            ts = data.get("generated_at")
            if isinstance(ts, str) and ts:
                return ts
    return "2026-01-01T00:00:00Z"


def _make_validator(schema_path: pathlib.Path) -> jsonschema.Draft202012Validator:
    schema = _load_json(schema_path)
    return jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())


def classify_distribution_policy(
    provider: str,
    rights: dict[str, Any] | None,
    *,
    clearance_policy: dict[str, Any] | None | object = CLEARANCE_UNSET,
    clearance_path: pathlib.Path | str | None = None,
    now: datetime | str | None = None,
    dataset: dict[str, Any] | None = None,
) -> str:
    """Fail-closed Zone A vs Zone B classification via policy/source-legal-clearance.v1.json."""
    return evaluate_distribution_policy(
        provider,
        rights,
        clearance_policy=clearance_policy,
        clearance_path=clearance_path,
        now=now,
        dataset=dataset,
    )


def _clean_rights_block(rights: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(rights, dict):
        return {
            "commercial_ok": None,
            "derivative_ok": None,
            "third_party_rights": None,
            "license_code": None,
            "observed_at": None,
        }
    return {
        **{key: rights[key] for key in ("is_free", "fetch_status", "expires_at") if key in rights},
        "commercial_ok": rights["commercial_ok"] if isinstance(rights.get("commercial_ok"), bool) else None,
        "derivative_ok": rights["derivative_ok"] if isinstance(rights.get("derivative_ok"), bool) else None,
        "third_party_rights": (
            rights["third_party_rights"] if isinstance(rights.get("third_party_rights"), bool) else None
        ),
        "license_code": str(rights["license_code"]) if rights.get("license_code") is not None else None,
        "observed_at": str(rights["observed_at"]) if rights.get("observed_at") is not None else None,
    }


def _normalize_scalar_type(raw_type: str | None) -> tuple[str, bool, str | None, list[str] | None]:
    """Normalize upstream parameter type annotations into canonical type, required, default, enum."""
    raw = str(raw_type or "").strip()
    if not raw:
        return "unknown", False, None, None

    required = "(필수)" in raw or "필수" in raw and "(선택)" not in raw
    base_clean = re.sub(r"\([^)]*\)", "", raw).strip()

    default_val: str | None = None
    enum_vals: list[str] | None = None
    if ":" in base_clean:
        type_part, constraint = (part.strip() for part in base_clean.split(":", 1))
        if constraint and not constraint.isdigit():
            default_val = constraint
            enum_vals = [constraint]
    else:
        type_part = base_clean

    lowered = type_part.lower()
    if enum_vals is not None and lowered in {"char", "string", "str"}:
        canonical = "enum"
    elif any(tok in lowered for tok in ("int", "long", "정수")):
        canonical = "integer"
    elif any(tok in lowered for tok in ("float", "double", "decimal", "num", "실수")):
        canonical = "number"
    elif any(tok in lowered for tok in ("bool", "여부")):
        canonical = "boolean"
    elif any(tok in lowered for tok in ("date", "time", "dttm", "일자", "날짜")):
        canonical = "date"
    elif any(tok in lowered for tok in ("str", "char", "text", "varchar")):
        canonical = "string"
    else:
        canonical = "unknown"

    return canonical, required, default_val, enum_vals


def _normalize_request_param(
    name: str,
    raw_type: str | None,
    description: str | None,
    required_override: bool | None = None,
) -> dict[str, Any]:
    canonical, inferred_req, default_val, enum_vals = _normalize_scalar_type(raw_type)
    required = required_override if isinstance(required_override, bool) else inferred_req
    desc_clean = str(description).strip() if description is not None else None
    if desc_clean == "":
        desc_clean = None
    return {
        "name": name,
        "type": canonical,
        "required": required,
        "description": desc_clean,
        "default": default_val,
        "enum": enum_vals,
    }


def _normalize_response_field(name: str, raw_type: str | None, description: str | None) -> dict[str, Any]:
    canonical, _, _, _ = _normalize_scalar_type(raw_type)
    desc_clean = str(description).strip() if description is not None else None
    if desc_clean == "":
        desc_clean = None
    return {
        "name": name,
        "type": canonical,
        "nullable": True,
        "description": desc_clean,
    }


def _assembly_rights_from_ccl(ccl_nm: str | None, observed_at: str | None) -> dict[str, Any]:
    label = str(ccl_nm or "").strip()
    if label == "출처표시":
        return {
            "commercial_ok": True,
            "derivative_ok": True,
            "third_party_rights": False,
            "license_code": "kogl_1",
            "observed_at": observed_at,
        }
    if label == "출처표시 + 상업적 이용금지":
        return {
            "commercial_ok": False,
            "derivative_ok": True,
            "third_party_rights": False,
            "license_code": "kogl_2",
            "observed_at": observed_at,
        }
    return {
        "commercial_ok": None,
        "derivative_ok": None,
        "third_party_rights": None,
        "license_code": label or None,
        "observed_at": observed_at,
    }


def import_open_assembly(
    source_dir: pathlib.Path,
    generated_at: str,
    *,
    clearance_policy: dict[str, Any] | None | object = CLEARANCE_UNSET,
    clearance_path: pathlib.Path | str | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Import factual National Assembly API specs into canonical datapan.api-spec.v1."""
    all_apis_path = source_dir / "all_apis.json"
    all_apis_doc = _load_json(all_apis_path)
    rows = all_apis_doc["OPENSRVAPI"][1]["row"]

    datasets: list[dict[str, Any]] = []
    for row in sorted(rows, key=lambda r: str(r.get("INF_ID") or "")):
        inf_id = required_id(row, "INF_ID")
        spec_file = source_dir / f"{inf_id}.json"
        if not spec_file.exists():
            raise FileNotFoundError(f"missing assembly spec file: {spec_file}")
        raw_spec = _load_json(spec_file)

        endpoint_url = str(raw_spec.get("endpoint_url") or "").strip()
        endpoint_code = str(raw_spec.get("endpoint") or "").strip() or endpoint_url.rsplit("/", 1)[-1]
        portal_url = str(row.get("SRV_URL") or "").strip()
        if not portal_url.startswith(("http://", "https://")):
            portal_url = None
        observed_at = str(row.get("LOAD_DTTM") or "").strip() or None
        rights = _assembly_rights_from_ccl(row.get("CCL_NM"), observed_at)

        req_params: list[dict[str, Any]] = []
        seen_req: set[str] = set()
        for item in raw_spec.get("request_params") or []:
            name = str(item.get("name") or "").strip()
            if not name or name.lower() in ASSEMBLY_MANAGED_PARAMS or name in seen_req:
                continue
            seen_req.add(name)
            req_params.append(
                _normalize_request_param(
                    name=name,
                    raw_type=item.get("type"),
                    description=item.get("description"),
                    required_override=item.get("required") if isinstance(item.get("required"), bool) else None,
                )
            )

        resp_fields: list[dict[str, Any]] = []
        seen_resp: set[str] = set()
        for item in raw_spec.get("response_fields") or []:
            name = str(item.get("name") or "").strip()
            if not name or name in seen_resp:
                continue
            seen_resp.add(name)
            resp_fields.append(
                _normalize_response_field(
                    name=name,
                    raw_type=item.get("type"),
                    description=item.get("description"),
                )
            )

        title = str(row.get("INF_NM") or "").strip() or inf_id
        desc = str(row.get("INF_EXP") or "").strip() or None
        org = str(row.get("ORG_NM") or "").strip() or "국회사무처"
        cat = str(row.get("CATE_NM") or "").strip() or None

        datasets.append(
            {
                "dataset_id": inf_id,
                "title": title,
                "description": desc,
                "organization": org,
                "category": cat,
                "portal_url": portal_url,
                "distribution_policy": classify_distribution_policy(
                    "open_assembly",
                    rights,
                    clearance_policy=clearance_policy,
                    clearance_path=clearance_path,
                    now=now,
                ),
                "rights": _clean_rights_block(rights),
                "operations": [
                    {
                        "operation_id": endpoint_code,
                        "operation_name": title,
                        "protocol": "REST",
                        "method": "GET",
                        "endpoint": endpoint_url,
                        "fixed_params": {},
                        "auth_params": ["KEY"],
                        "request_params": req_params,
                        "response_fields": resp_fields,
                        "response_hint": {"root_key": endpoint_code, "item_key": "row"},
                    }
                ],
            }
        )

    return {
        "schema_version": SPEC_SCHEMA_VERSION,
        "source_id": "open_assembly",
        "provider": "open.assembly.go.kr",
        "display_name": "열린국회정보 Open API",
        "generated_at": generated_at,
        "dialect": ASSEMBLY_DIALECT,
        "datasets": datasets,
    }


def _clean_law_url(raw_url: str) -> tuple[str, dict[str, str]]:
    cleaned = re.sub(r"요청\s*$", "", str(raw_url or "").strip()).strip()
    parts = urllib.parse.urlsplit(cleaned)
    scheme = "https" if parts.netloc == "www.law.go.kr" else parts.scheme
    base_url = f"{scheme}://{parts.netloc}{parts.path}"
    qs = urllib.parse.parse_qs(parts.query, keep_blank_values=False)
    fixed_params = {k: vals[0].strip() for k, vals in sorted(qs.items()) if vals and vals[0].strip()}
    return base_url, fixed_params


def import_law_go_kr(source_dir: pathlib.Path, generated_at: str) -> dict[str, Any]:
    """Import factual National Law Information Center specs into canonical datapan.api-spec.v1."""
    root_keys_path = source_dir / "_root_keys.json"
    root_keys = _load_json(root_keys_path) if root_keys_path.exists() else {}

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    guide_paths = sorted(p for p in source_dir.glob("*.json") if not p.name.startswith("_"))

    for path in guide_paths:
        raw = _load_json(path)
        op_id = str(raw.get("html_name") or path.stem).strip()
        op_name = str(raw.get("label") or op_id).strip()
        base_url, fixed_params = _clean_law_url(str(raw.get("request_url") or ""))
        target = fixed_params.get("target") or op_id

        req_params: list[dict[str, Any]] = []
        seen_req: set[str] = set()
        for item in raw.get("params") or []:
            name = str(item.get("요청변수") or "").strip()
            if not name or name.lower() in LAW_MANAGED_PARAMS or name in seen_req:
                continue
            seen_req.add(name)
            norm = _normalize_request_param(
                name=name,
                raw_type=item.get("값"),
                description=item.get("설명"),
            )
            if name == "mobileYn" and norm["default"]:
                fixed_params["mobileYn"] = str(norm["default"])
                continue
            req_params.append(norm)

        resp_fields: list[dict[str, Any]] = []
        seen_resp: set[str] = set()
        for item in raw.get("response") or []:
            name = str(item.get("필드") or "").strip()
            if not name or name in seen_resp:
                continue
            seen_resp.add(name)
            resp_fields.append(
                _normalize_response_field(
                    name=name,
                    raw_type=item.get("값"),
                    description=item.get("설명"),
                )
            )

        rk_entry = root_keys.get(target) if isinstance(root_keys, dict) else None
        is_list_op = "List" in op_id or "Search" in base_url
        root_key = str(rk_entry["root_key"]) if isinstance(rk_entry, dict) and rk_entry.get("root_key") and is_list_op else None
        item_key = str(rk_entry["item_key"]) if isinstance(rk_entry, dict) and rk_entry.get("item_key") and is_list_op else None

        grouped[target].append(
            {
                "operation_id": op_id,
                "operation_name": op_name,
                "protocol": "REST",
                "method": "GET",
                "endpoint": base_url,
                "fixed_params": dict(sorted(fixed_params.items())),
                "auth_params": ["OC"],
                "request_params": req_params,
                "response_fields": resp_fields,
                "response_hint": {"root_key": root_key, "item_key": item_key},
            }
        )

    datasets: list[dict[str, Any]] = []
    for target in sorted(grouped):
        ops = sorted(grouped[target], key=lambda item: item["operation_id"])
        primary_title = ops[0]["operation_name"]
        datasets.append(
            {
                "dataset_id": target,
                "title": primary_title,
                "description": None,
                "organization": "법제처",
                "category": "법령·판례",
                "portal_url": "https://open.law.go.kr/LSO/openApi/guideList.do",
                "distribution_policy": "byo_local_only",
                "rights": _clean_rights_block(None),
                "operations": ops,
            }
        )

    return {
        "schema_version": SPEC_SCHEMA_VERSION,
        "source_id": "law_go_kr",
        "provider": "www.law.go.kr",
        "display_name": "국가법령정보 공동활용 Open API",
        "generated_at": generated_at,
        "dialect": LAW_DIALECT,
        "datasets": datasets,
    }


def compile_data_go_kr(
    operation_manifest_path: pathlib.Path,
    registry_path: pathlib.Path,
    generated_at: str,
    *,
    source_rights_path: pathlib.Path | None = None,
    clearance_policy: dict[str, Any] | None | object = CLEARANCE_UNSET,
    clearance_path: pathlib.Path | str | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Compile data.go.kr operation manifest + registry metadata into canonical datapan.api-spec.v1."""
    manifest = load_unique_json(operation_manifest_path)
    reg_by_id = registry_index(load_registry(registry_path, manifest))
    rights_map = {}
    provenance = {}
    if source_rights_path is not None:
        snapshot = load_unique_json(source_rights_path)
        rights_map = validated_rights(snapshot, reg_by_id, now)
        # Package generation time is not evidence of a fresh source snapshot.
        provenance["rights_snapshot"] = {k: snapshot[k] for k in ("generated_at", "expires_at") if k in snapshot}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for op, ds_id, _, op_reg in validate_source_identities(manifest, reg_by_id):
        prov = op["provenance"]
        protocol = str(op.get("protocol") or "").strip()
        if protocol not in {"REST", "SOAP"}:
            continue
        transport = op.get("transport") or {}
        endpoint = str(transport.get("endpoint") or "").strip()
        if not endpoint.startswith(("http://", "https://")):
            continue
        op_id = op["operation_id"]
        op_name = prov["operation_name"].strip()
        raw_method = str(transport.get("method") or "").strip().upper()
        method = raw_method if raw_method in {"GET", "POST", "PUT", "DELETE"} else ("POST" if protocol == "SOAP" else "GET")

        reqs = op.get("requirements") or {}
        auth_params = [str(x) for x in (reqs.get("auth_parameter_names") or []) if str(x).strip()]
        approval_params = set(str(x) for x in (reqs.get("approval_parameter_names") or []) if str(x).strip())

        req_params: list[dict[str, Any]] = []
        for rp in op_reg.get("request_params", []):
            pname = rp["name"]
            if pname in auth_params or pname.lower() in DATA_GO_KR_MANAGED_PARAMS:
                continue
            req_params.append(
                _normalize_request_param(
                    name=pname,
                    raw_type=rp.get("type") or rp.get("format"),
                    description=rp.get("label") or rp.get("description"),
                    required_override=True if pname in approval_params else None,
                )
            )

        resp_fields: list[dict[str, Any]] = []
        for rf in op_reg.get("response_params", []):
            fname = rf["name"]
            resp_fields.append(
                _normalize_response_field(
                    name=fname,
                    raw_type=rf.get("type"),
                    description=rf.get("label") or rf.get("description"),
                )
            )

        grouped[ds_id].append(
            {
                "operation_id": op_id,
                "operation_name": op_name,
                "protocol": protocol,
                "method": method,
                "endpoint": endpoint,
                "fixed_params": {},
                "auth_params": auth_params or ["serviceKey"],
                "request_params": req_params,
                "response_fields": resp_fields,
                "response_hint": {"root_key": "response", "item_key": "item"},
            }
        )

    datasets: list[dict[str, Any]] = []
    for ds_id in sorted(grouped):
        ops = sorted(grouped[ds_id], key=lambda item: item["operation_id"])
        meta = reg_by_id[ds_id]
        portal_url = meta["source"]["url"]
        raw_rights = rights_map.get(ds_id)
        if raw_rights is not None:
            raw_rights = restrict_expiry(raw_rights, meta)
        title = str(meta.get("title") or "").strip() or ops[0]["operation_name"] or ds_id
        desc = str(meta.get("description") or "").strip() or None
        org = str(meta.get("organization") or "").strip() or None
        cat = str(meta.get("source_category") or "").strip() or None
        datasets.append(
            {
                "dataset_id": ds_id,
                "title": title,
                "description": desc,
                "organization": org,
                "category": cat,
                "portal_url": portal_url,
                "distribution_policy": classify_distribution_policy(
                    "data.go.kr",
                    raw_rights,
                    clearance_policy=clearance_policy,
                    clearance_path=clearance_path,
                    now=now,
                    dataset=meta if meta else None,
                ),
                "rights": _clean_rights_block(raw_rights),
                "operations": ops,
            }
        )

    return {
        "schema_version": SPEC_SCHEMA_VERSION,
        "source_id": "data_go_kr",
        "provider": "data.go.kr",
        "display_name": "공공데이터포털 Open API",
        "generated_at": generated_at,
        **provenance,
        "dialect": DATA_GO_KR_DIALECT,
        "datasets": datasets,
    }


def _build_deterministic_tar_gz(arcname: str, payload: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tf:
            info = tarfile.TarInfo(name=arcname)
            info.size = len(payload)
            info.mode = 0o644
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def _write_if_changed(path: pathlib.Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() == content:
        return
    path.write_bytes(content)


def validate_spec_ids(payload):
    source = canonicalize_source_id(required_id(payload, "source_id"))
    provider = canonicalize_source_id(required_id(payload, "provider"))
    if source != provider and "data_go_kr" in (source, provider):
        raise ValueError("conflicting embedded provider")
    operation_name(payload, "display_name")
    datasets = unique_index(payload["datasets"], "dataset_id")
    for dataset_id, dataset in datasets.items():
        operation_name(dataset, "title")
        if source == "data_go_kr":
            check_portal(dataset_id, dataset.get("portal_url"))
    operations = unique_index((op for ds in datasets.values() for op in ds["operations"]), "operation_id")
    for op in operations.values():
        operation_name(op)
        check_endpoint(required_id(op, "endpoint"))
        request = parameter_index(op.get("request_params", []))
        response = parameter_index(op.get("response_fields", []))
        if "request_params" in op:
            op["request_params"] = list(request.values())
        if "response_fields" in op:
            op["response_fields"] = list(response.values())
        # Fixed and authentication keys also occupy the outgoing request namespace.
        for name in [*op.get("auth_params", []), *op.get("fixed_params", {})]:
            if not isinstance(name, str) or not name.strip() or name.strip() != name or name in request:
                raise ValueError("invalid or duplicate request parameter")
            request[name] = None
        if source == "data_go_kr":
            if not re.fullmatch(r"[0-9a-f]{64}", op["operation_id"]):
                raise ValueError("invalid embedded operation ID")
            if (op.get("protocol"), op.get("method")) not in (("REST", "GET"), ("SOAP", "POST")):
                raise ValueError("conflicting embedded transport")


def _enforce_spec_clearance(
    payload: dict[str, Any],
    *,
    clearance_policy: dict[str, Any] | None | object = CLEARANCE_UNSET,
    clearance_path: pathlib.Path | str | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Re-evaluate every dataset's distribution_policy against canonical clearance."""
    source_id = required_id(payload, "source_id")
    provider = required_id(payload, "provider")
    provider_consistent = canonicalize_source_id(provider) == canonicalize_source_id(source_id)
    if not provider_consistent and "data_go_kr" in (canonicalize_source_id(provider), canonicalize_source_id(source_id)):
        raise ValueError("conflicting embedded provider")
    is_data_go_kr = canonicalize_source_id(source_id) == "data_go_kr"
    if is_data_go_kr and "rights_snapshot" in payload:
        snapshot = payload["rights_snapshot"]
        if not isinstance(snapshot, dict):
            raise ValueError("invalid rights snapshot")
        check_time(snapshot, "generated_at", now)
    updated_datasets: list[dict[str, Any]] = []
    for ds in payload.get("datasets") or []:
        if not isinstance(ds, dict):
            continue
        # Repackaging may narrow, never grant, distribution rights. Older
        # archives can lack the evidence that originally required BYO.
        rights = ds.get("rights") or {}
        evidence_complete = not is_data_go_kr or (
            rights.get("is_free") is True and rights.get("fetch_status") == "ok"
        )
        if provider_consistent and evidence_complete and ds.get("distribution_policy") == "hosted_pack_ok":
            policy = classify_distribution_policy(
                source_id or provider,
                ds.get("rights"),
                clearance_policy=clearance_policy,
                clearance_path=clearance_path,
                now=now,
                dataset=ds,
            )
        else:
            policy = "byo_local_only"
        # Historical BYO-only sources may carry date-only or null observations.
        unobserved_byo = ds.get("distribution_policy") == "byo_local_only" and rights == _clean_rights_block(None)
        if policy == "hosted_pack_ok" or (is_data_go_kr and not unobserved_byo):
            check_time(rights, "observed_at", now)
        if is_data_go_kr and not unobserved_byo and "rights_snapshot" not in payload:
            raise ValueError("missing rights snapshot generated_at")
        updated_datasets.append({**ds, "distribution_policy": policy})
    return {**payload, "datasets": updated_datasets}


def build_archives(
    specs_dir: pathlib.Path,
    archive_dir: pathlib.Path,
    *,
    spec_validator: jsonschema.Draft202012Validator,
    index_validator: jsonschema.Draft202012Validator,
    generated_at: str,
    operation_manifest: pathlib.Path,
    registry_path: pathlib.Path,
    source_rights: pathlib.Path | None = None,
    clearance_policy: dict[str, Any] | None | object = CLEARANCE_UNSET,
    clearance_path: pathlib.Path | str | None = None,
    now: datetime | str | None = None,
    check_only: bool = False,
) -> dict[str, Any]:
    """Validate, package deterministic per-source .spec.tar.gz + index.json, or byte-check existing output."""
    specs: list[dict[str, Any]] = []
    for spec_path in sorted(specs_dir.glob("*.spec.json")):
        payload = load_unique_json(spec_path)
        validate_spec_ids(payload)
        payload = _enforce_spec_clearance(
            payload,
            clearance_policy=clearance_policy,
            clearance_path=clearance_path,
            now=now,
        )
        spec_validator.validate(payload)
        specs.append(payload)

    if source_rights is not None or (operation_manifest.exists() and registry_path.exists()):
        data_go_kr_spec = compile_data_go_kr(
            operation_manifest,
            registry_path,
            generated_at,
            source_rights_path=source_rights,
            clearance_policy=clearance_policy,
            clearance_path=clearance_path,
            now=now,
        )
        validate_spec_ids(data_go_kr_spec)
        spec_validator.validate(data_go_kr_spec)
        specs.append(data_go_kr_spec)

    if not specs:
        raise ValueError(f"no unified specs found in {specs_dir}")

    unique_index(specs, "source_id")
    specs.sort(key=lambda item: item["source_id"])
    source_entries: list[dict[str, Any]] = []
    expected_files: dict[str, bytes] = {}

    for spec in specs:
        source_id = spec["source_id"]
        encoded_spec = _compact_json_bytes(spec)
        archive_file = f"{source_id}.spec.tar.gz"
        archive_bytes = _build_deterministic_tar_gz(f"{source_id}.spec.json", encoded_spec)
        expected_files[archive_file] = archive_bytes

        datasets = spec["datasets"]
        hosted_count = sum(1 for ds in datasets if ds["distribution_policy"] == "hosted_pack_ok")
        byo_count = sum(1 for ds in datasets if ds["distribution_policy"] == "byo_local_only")
        op_count = sum(len(ds["operations"]) for ds in datasets)

        source_entries.append(
            {
                "source_id": source_id,
                "provider": spec["provider"],
                "display_name": spec["display_name"],
                "dataset_count": len(datasets),
                "operation_count": op_count,
                "hosted_pack_ok_count": hosted_count,
                "byo_local_only_count": byo_count,
                "spec_sha256": _sha256_bytes(encoded_spec),
                "archive_file": archive_file,
                "archive_sha256": _sha256_bytes(archive_bytes),
                "archive_bytes": len(archive_bytes),
            }
        )

    index_payload = {
        "schema_version": INDEX_SCHEMA_VERSION,
        "generated_at": generated_at,
        "sources": source_entries,
    }
    index_validator.validate(index_payload)
    expected_files["index.json"] = _pretty_json_bytes(index_payload)

    if check_only:
        for rel_name, expected in expected_files.items():
            target = archive_dir / rel_name
            if not target.exists():
                raise ValueError(f"missing archive artifact: {target}")
            if target.read_bytes() != expected:
                raise ValueError(f"archive byte mismatch for {target}")
    else:
        for rel_name, expected in expected_files.items():
            _write_if_changed(archive_dir / rel_name, expected)

    return index_payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--specs-dir", type=pathlib.Path, default=DEFAULT_SPECS_DIR)
    parser.add_argument("--spec-schema", type=pathlib.Path, default=DEFAULT_SPEC_SCHEMA)
    parser.add_argument("--index-schema", type=pathlib.Path, default=DEFAULT_INDEX_SCHEMA)
    parser.add_argument("--manifest", type=pathlib.Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--generated-at", default=None)
    parser.add_argument("--import-open-assembly", type=pathlib.Path, default=None)
    parser.add_argument("--import-law-go-kr", type=pathlib.Path, default=None)
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--archive-dir", type=pathlib.Path, default=None)
    parser.add_argument("--check-archives", type=pathlib.Path, default=None)
    parser.add_argument("--operation-manifest", type=pathlib.Path, default=DEFAULT_OPERATION_MANIFEST)
    parser.add_argument("--registry", type=pathlib.Path, default=DEFAULT_DATA_GO_KR_REGISTRY)
    parser.add_argument("--source-rights", type=pathlib.Path, default=None)
    parser.add_argument("--clearance", type=pathlib.Path, default=DEFAULT_CLEARANCE)
    args = parser.parse_args(argv)

    spec_validator = _make_validator(args.spec_schema)
    index_validator = _make_validator(args.index_schema)
    generated_at = args.generated_at or _default_generated_at(args.manifest)

    if args.import_open_assembly is not None:
        payload = import_open_assembly(
            args.import_open_assembly,
            generated_at,
            clearance_path=args.clearance,
        )
        validate_spec_ids(payload)
        spec_validator.validate(payload)
        out = args.specs_dir / "open_assembly.spec.json"
        _write_if_changed(out, _pretty_json_bytes(payload))
        print(f"wrote {out} (datasets={len(payload['datasets'])})")

    if args.import_law_go_kr is not None:
        payload = import_law_go_kr(args.import_law_go_kr, generated_at)
        validate_spec_ids(payload)
        spec_validator.validate(payload)
        out = args.specs_dir / "law_go_kr.spec.json"
        op_count = sum(len(ds["operations"]) for ds in payload["datasets"])
        _write_if_changed(out, _pretty_json_bytes(payload))
        print(f"wrote {out} (datasets={len(payload['datasets'])}, operations={op_count})")

    if args.validate:
        checked = set()
        for spec_path in sorted(args.specs_dir.glob("*.spec.json")):
            payload = load_unique_json(spec_path)
            validate_spec_ids(payload)
            if payload["source_id"] in checked:
                raise ValueError("duplicate source_id")
            checked.add(payload["source_id"])
            spec_validator.validate(payload)
            enforced = _enforce_spec_clearance(payload, clearance_path=args.clearance)
            drifted = [
                ds["dataset_id"]
                for ds, exp in zip(payload["datasets"], enforced["datasets"], strict=True)
                if ds["distribution_policy"] != exp["distribution_policy"]
            ]
            if drifted:
                print(
                    f"clearance policy mismatch in {spec_path}: {len(drifted)} dataset(s) "
                    f"(first={drifted[0]}) disagree with {args.clearance}",
                    file=sys.stderr,
                )
                return 1
            op_count = sum(len(ds["operations"]) for ds in payload["datasets"])
            print(f"ok {spec_path} (source_id={payload['source_id']}, datasets={len(payload['datasets'])}, ops={op_count})")
        if not checked:
            print(f"no *.spec.json files found in {args.specs_dir}", file=sys.stderr)
            return 1

    if args.archive_dir is not None:
        index_payload = build_archives(
            args.specs_dir,
            args.archive_dir,
            spec_validator=spec_validator,
            index_validator=index_validator,
            generated_at=generated_at,
            operation_manifest=args.operation_manifest,
            registry_path=args.registry,
            source_rights=args.source_rights,
            clearance_path=args.clearance,
            check_only=False,
        )
        print(f"archived {len(index_payload['sources'])} sources into {args.archive_dir}")

    if args.check_archives is not None:
        index_payload = build_archives(
            args.specs_dir,
            args.check_archives,
            spec_validator=spec_validator,
            index_validator=index_validator,
            generated_at=generated_at,
            operation_manifest=args.operation_manifest,
            registry_path=args.registry,
            source_rights=args.source_rights,
            clearance_path=args.clearance,
            check_only=True,
        )
        print(f"ok archives verified ({len(index_payload['sources'])} sources) in {args.check_archives}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
