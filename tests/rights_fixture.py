"""Build complete v1 inputs before injecting individual faults."""
import runpy
from datetime import UTC, datetime
from pathlib import Path

_build = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/generate-source-rights-catalog.py"))[
    "build_source_rights_catalog"
]


def snapshot(entries, stamp=None):
    stamp = stamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    defaults = {
        "provider": "data.go.kr", "license_raw": "", "license_url": "",
        "fetch_status": "ok", "is_free": True,
    }
    rows = [defaults | {"source_url": catalog_url(row["spec_id"])} | row | {"observed_at": stamp} for row in entries]
    return _build(rows, generated_at=stamp)


def catalog_url(key):
    return f"https://www.data.go.kr/catalog/{key}/openapi.json"


_generate = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/generate-data-go-kr-operation-manifest.py"))["build"]


def complete_manifest(sample):
    """Generate full contracts, retaining fixture order and explicit provider faults."""
    rows = []
    for op in sample["operations"]:
        prov = op["provenance"]
        key, system = prov["dataset_id"], prov["source_system"]
        raw = {"operation_seq": prov["upstream_operation_key"]}
        url = catalog_url(key)
        if system == "safetydata.go.kr":
            raw = {"source_interface_id": prov["upstream_operation_key"], "source_api_type": "REST"}
            url = "https://www.safetydata.go.kr/disaster-data/view?dataSn=100"
        req = op["requirements"]
        names = req["auth_parameter_names"] + req["approval_parameter_names"]
        rows.append({"id": key, "source": {"raw": {"api_type": op["protocol"]}}, "operations": [{
            "name": prov["operation_name"], "endpoint": op["transport"]["endpoint"],
            "source": {"system": system, "url": url, "raw": raw},
            "request_params": [{"name": name} for name in names],
        }]})
    result = _generate(rows)
    def identity(op):
        return op["provenance"]["dataset_id"], op["provenance"]["upstream_operation_key"]
    generated = {identity(op): op for op in result["operations"]}
    result["operations"] = [generated[identity(op)] for op in sample["operations"]]
    for original, op in zip(sample["operations"], result["operations"], strict=True):
        op["provenance"]["provider"] = original["provenance"]["provider"]
    return result
