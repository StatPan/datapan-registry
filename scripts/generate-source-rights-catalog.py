#!/usr/bin/env python3
"""Generate a deterministic datapan.source-rights.v1 catalog from observed upstream metadata.

Supports official data.go.kr catalog JSON-LD payloads
(https://www.data.go.kr/catalog/{list_id}/openapi.json) as well as pre-collected
observation JSONL records so builds stay offline-reproducible and CI-safe.

Per docs/source-rights.md, preserving observed upstream license metadata does
not relicense upstream data as Apache-2.0 or grant a sublicense. Upstream terms
remain controlling.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from collections import Counter
from datetime import UTC, datetime
from typing import Any

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
from rights_inputs import AmbiguousEvidence, parse_unique_json, required_id, unique_index

SCHEMA_VERSION = "datapan.source-rights.v1"
DEFAULT_PROVIDER = "data.go.kr"
RIGHTS_BOUNDARY_NOTE = (
    "Observed upstream license metadata only; does not relicense upstream "
    "datasets under Apache-2.0 or grant a sublicense. Upstream provider terms "
    "remain controlling (see docs/source-rights.md)."
)
CATALOG_JSONLD_URL_TEMPLATE = "https://www.data.go.kr/catalog/{spec_id}/openapi.json"


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean_opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def classify_license(license_raw: str, license_url: str = "") -> dict[str, Any]:
    """Classify an observed Korean public-data license notice conservatively.

    Returns canonical ``license_code`` plus explicit ``third_party_rights``,
    ``commercial_ok``, and ``derivative_ok`` booleans (or ``None`` when unknown).
    """
    raw = (license_raw or "").strip()
    url = (license_url or "").strip()
    compact = raw.replace(" ", "")

    if not raw and not url:
        return {
            "license_code": "missing",
            "third_party_rights": None,
            "commercial_ok": None,
            "derivative_ok": None,
        }

    third_party = "제3자권리" in compact
    non_commercial_marker = (
        "상업적이용금지" in compact
        or "비영리" in compact
        or "licenseType2" in url
        or "licenseType4" in url
    )
    no_deriv_marker = (
        "변경금지" in compact
        or "licenseType3" in url
        or "licenseType4" in url
    )

    if "이용허락범위제한없음" in compact or "제한없음" in compact:
        code = "unrestricted"
    elif "제0유형" in compact or "자유이용" in compact:
        code = "kogl_0"
    elif "제1유형" in compact or "licenseType1" in url:
        code = "kogl_1"
    elif "제2유형" in compact or "licenseType2" in url:
        code = "kogl_2"
    elif "제3유형" in compact or "licenseType3" in url:
        code = "kogl_3"
    elif "제4유형" in compact or "licenseType4" in url:
        code = "kogl_4"
    elif "비영리" in compact and "동일조건변경허락" in compact:
        code = "cc_by_nc_sa"
    else:
        code = "other"

    if code in {"unrestricted", "kogl_0", "kogl_1"}:
        commercial_ok: bool | None = not non_commercial_marker
        derivative_ok: bool | None = not no_deriv_marker
    elif code == "kogl_2":
        commercial_ok = False
        derivative_ok = not no_deriv_marker
    elif code == "kogl_3":
        commercial_ok = not non_commercial_marker
        derivative_ok = False
    elif code == "kogl_4":
        commercial_ok = False
        derivative_ok = False
    elif code == "cc_by_nc_sa":
        commercial_ok = False
        derivative_ok = not no_deriv_marker
    else:
        commercial_ok = False if non_commercial_marker else None
        derivative_ok = False if no_deriv_marker else None

    return {
        "license_code": code,
        "third_party_rights": third_party,
        "commercial_ok": commercial_ok,
        "derivative_ok": derivative_ok,
    }


def parse_catalog_jsonld(
    spec_id: str,
    payload: dict[str, Any],
    *,
    observed_at: str,
    provider: str = DEFAULT_PROVIDER,
    source_url: str | None = None,
    external_link_url: str | None = None,
) -> dict[str, Any]:
    """Parse one official data.go.kr /catalog/{id}/openapi.json JSON-LD object."""
    # Never substitute a request ID or a normalized alias for source evidence.
    if required_id(payload, "identifier") != spec_id:
        raise AmbiguousEvidence("response identifier does not match requested dataset")
    for alias in ("spec_id", "list_id", "dataset_id"):
        if alias in payload and payload[alias] != spec_id:
            raise AmbiguousEvidence("conflicting response identifier")
    lic = payload.get("license")
    if isinstance(lic, dict):
        license_raw = str(lic.get("name") or "").strip()
        license_url = str(lic.get("url") or "").strip()
    elif isinstance(lic, str):
        license_raw = lic.strip()
        license_url = ""
    else:
        license_raw = ""
        license_url = ""

    props: dict[str, str] = {}
    additional = payload.get("additionalProperty")
    if isinstance(additional, list):
        for item in additional:
            if isinstance(item, dict) and item.get("name"):
                props[str(item["name"]).strip()] = str(item.get("value") or "").strip()

    creator = payload.get("creator")
    organization: str | None = None
    if isinstance(creator, dict):
        organization = _clean_opt_str(creator.get("name"))
    elif isinstance(creator, str):
        organization = _clean_opt_str(creator)

    is_free_val = payload.get("isAccessibleForFree")
    is_free = is_free_val if isinstance(is_free_val, bool) else None

    classified = classify_license(license_raw, license_url)
    return {
        "spec_id": str(spec_id).strip(),
        "provider": provider,
        "source_url": source_url or CATALOG_JSONLD_URL_TEMPLATE.format(spec_id=spec_id),
        "fetch_status": "ok",
        "api_type": _clean_opt_str(props.get("제공형태")),
        "title": _clean_opt_str(payload.get("name")),
        "organization": organization,
        "license_code": classified["license_code"],
        "license_raw": license_raw,
        "license_url": license_url,
        "third_party_rights": classified["third_party_rights"],
        "commercial_ok": classified["commercial_ok"],
        "derivative_ok": classified["derivative_ok"],
        "is_free": is_free,
        "update_cycle": _clean_opt_str(props.get("업데이트 주기")),
        "modified_at": _clean_opt_str(payload.get("dateModified")),
        "external_link_url": _clean_opt_str(external_link_url),
        "observed_at": observed_at,
    }


def normalize_observation_record(
    raw: dict[str, Any],
    *,
    default_observed_at: str,
    provider: str = DEFAULT_PROVIDER,
) -> dict[str, Any]:
    """Normalize either a JSON-LD observation wrapper or a pre-collected JSONL row."""
    if not isinstance(raw, dict) or "entries" in raw:
        raise ValueError("expected a single observation")
    ids = {required_id(raw, key) for key in ("identifier", "spec_id", "list_id") if key in raw}
    if len(ids) != 1 or ("dataset_id" in raw and required_id(raw, "dataset_id") not in ids):
        raise ValueError("missing or conflicting observation identifier")
    spec_id = ids.pop()
    if raw.get("@type") == "Dataset":
        return parse_catalog_jsonld(
            spec_id,
            raw,
            observed_at=str(raw.get("observed_at") or default_observed_at),
            provider=provider,
        )

    observed_at = str(raw.get("observed_at") or raw.get("fetched_at") or default_observed_at)
    raw_status = str(raw.get("fetch_status") or "ok")
    if raw_status == "ok":
        fetch_status = "ok"
    elif raw_status == "not_found":
        fetch_status = "not_found"
    else:
        fetch_status = "error"

    source_url = str(
        raw.get("source_url")
        or CATALOG_JSONLD_URL_TEMPLATE.format(spec_id=spec_id)
    )

    if fetch_status != "ok":
        return {
            "spec_id": spec_id,
            "provider": str(raw.get("provider") or provider),
            "source_url": source_url,
            "fetch_status": fetch_status,
            "api_type": _clean_opt_str(raw.get("api_type") or raw.get("catalog_api_type")),
            "title": _clean_opt_str(raw.get("title") or raw.get("catalog_list_title")),
            "organization": _clean_opt_str(
                raw.get("organization") or raw.get("org_nm") or raw.get("catalog_org_nm")
            ),
            "license_code": "missing",
            "license_raw": "",
            "license_url": "",
            "third_party_rights": None,
            "commercial_ok": None,
            "derivative_ok": None,
            "is_free": None,
            "update_cycle": None,
            "modified_at": None,
            "external_link_url": None,
            "observed_at": observed_at,
        }

    license_raw = str(
        raw.get("license_raw")
        or raw.get("license_jsonld")
        or raw.get("license_html")
        or ""
    ).strip()
    license_url = str(raw.get("license_url") or "").strip()
    classified = classify_license(license_raw, license_url)

    cost = str(raw.get("cost") or "").strip()
    if isinstance(raw.get("is_free"), bool):
        is_free: bool | None = raw["is_free"]
    elif cost == "무료":
        is_free = True
    elif cost == "유료":
        is_free = False
    else:
        is_free = None

    return {
        "spec_id": spec_id,
        "provider": str(raw.get("provider") or provider),
        "source_url": source_url,
        "fetch_status": "ok",
        "api_type": _clean_opt_str(raw.get("api_type") or raw.get("catalog_api_type")),
        "title": _clean_opt_str(raw.get("title") or raw.get("catalog_list_title")),
        "organization": _clean_opt_str(
            raw.get("organization") or raw.get("org_nm") or raw.get("catalog_org_nm")
        ),
        "license_code": classified["license_code"],
        "license_raw": license_raw,
        "license_url": license_url,
        "third_party_rights": classified["third_party_rights"],
        "commercial_ok": classified["commercial_ok"],
        "derivative_ok": classified["derivative_ok"],
        "is_free": is_free,
        "update_cycle": _clean_opt_str(raw.get("update_cycle")),
        "modified_at": _clean_opt_str(raw.get("modified_at")),
        "external_link_url": _clean_opt_str(
            raw.get("external_link_url") or raw.get("link_url")
        ),
        "observed_at": observed_at,
    }


def _count_key(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "unknown"
    return str(value)


def build_source_rights_catalog(
    entries: list[dict[str, Any]],
    *,
    provider: str = DEFAULT_PROVIDER,
    generated_at: str | None = None,
    observation_source: str = "data.go.kr catalog json-ld",
) -> dict[str, Any]:
    """Assemble a deterministic datapan.source-rights.v1 catalog document."""
    indexed = unique_index(entries, "spec_id")
    sorted_entries = [indexed[key] for key in sorted(indexed)]
    ok_entries = [e for e in sorted_entries if e["fetch_status"] == "ok"]

    summary = {
        "fetch_status_counts": dict(
            sorted(Counter(e["fetch_status"] for e in sorted_entries).items())
        ),
        "license_code_counts": dict(
            sorted(Counter(e["license_code"] for e in ok_entries).items())
        ),
        "commercial_ok_counts": dict(
            sorted(Counter(_count_key(e["commercial_ok"]) for e in ok_entries).items())
        ),
        "derivative_ok_counts": dict(
            sorted(Counter(_count_key(e["derivative_ok"]) for e in ok_entries).items())
        ),
        "third_party_rights_counts": dict(
            sorted(
                Counter(_count_key(e["third_party_rights"]) for e in ok_entries).items()
            )
        ),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "provider": provider,
        "generated_at": generated_at or _utc_now_iso(),
        "observation_source": observation_source,
        "rights_boundary_note": RIGHTS_BOUNDARY_NOTE,
        "entry_count": len(sorted_entries),
        "summary": summary,
        "entries": sorted_entries,
    }


def load_observations(path: pathlib.Path, *, default_observed_at: str, provider: str) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if path.suffix.lower() == ".jsonl":
        raw_items = [parse_unique_json(line) for line in text.splitlines() if line.strip()]
    else:
        parsed = parse_unique_json(text)
        if isinstance(parsed, list):
            raw_items = parsed
        elif isinstance(parsed, dict) and isinstance(parsed.get("entries"), list):
            if parsed.keys() & {"spec_id", "list_id", "identifier", "dataset_id", "specs", "services"}:
                raise ValueError("ambiguous observation container")
            raw_items = parsed["entries"]
        elif isinstance(parsed, dict):
            raw_items = [parsed]
        else:
            raise ValueError(f"Unsupported observation container in {path}")
    entries = [
        normalize_observation_record(
            item, default_observed_at=default_observed_at, provider=provider
        )
        for item in raw_items
    ]
    unique_index(entries, "spec_id")
    return entries


def validate_against_schema(document: dict[str, Any], schema_path: pathlib.Path) -> None:
    import jsonschema  # type: ignore[import-untyped]

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.validate(instance=document, schema=schema)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a datapan.source-rights.v1 catalog from observed upstream metadata."
    )
    parser.add_argument("--input", required=True, type=pathlib.Path, help="Input JSON or JSONL observation file")
    parser.add_argument("--output", required=True, type=pathlib.Path, help="Output catalog JSON path")
    parser.add_argument("--provider", default=DEFAULT_PROVIDER)
    parser.add_argument("--generated-at", default=None)
    parser.add_argument("--observation-source", default="data.go.kr catalog json-ld")
    parser.add_argument(
        "--schema",
        type=pathlib.Path,
        default=pathlib.Path("schemas/datapan.source-rights.v1.schema.json"),
    )
    parser.add_argument("--validate", action="store_true", help="Validate output against JSON Schema")
    args = parser.parse_args(argv)

    generated_at = args.generated_at or _utc_now_iso()
    entries = load_observations(
        args.input, default_observed_at=generated_at, provider=args.provider
    )
    catalog = build_source_rights_catalog(
        entries,
        provider=args.provider,
        generated_at=generated_at,
        observation_source=args.observation_source,
    )
    if args.validate:
        validate_against_schema(catalog, args.schema)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "output": str(args.output),
                "entry_count": catalog["entry_count"],
                "summary": catalog["summary"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
