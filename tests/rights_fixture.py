"""Build complete v1 inputs before injecting individual faults."""
import hashlib
import json
import runpy
import tempfile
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


def registry_rows(sample):
    """Build one source row per sample operation, before injecting faults."""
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
        rows.append({"id": key, "provider": "data.go.kr",
                     "source": {"system": "data.go.kr", "url": catalog_url(key), "raw": {"api_type": op["protocol"]}},
                     "operations": [{
            "name": prov["operation_name"], "endpoint": op["transport"]["endpoint"],
            "source": {"system": system, "url": url, "raw": raw},
            "request_params": [{"name": name} for name in names],
        }]})
    return rows


def complete_manifest(sample, rows=None):
    """Generate full contracts, retaining fixture order and explicit provider faults."""
    result = _generate(registry_rows(sample) if rows is None else rows)
    def identity(op):
        return op["provenance"]["dataset_id"], op["provenance"]["upstream_operation_key"]
    generated = {identity(op): op for op in result["operations"]}
    result["operations"] = [generated[identity(op)] for op in sample["operations"]]
    for original, op in zip(sample["operations"], result["operations"], strict=True):
        op["provenance"]["provider"] = original["provenance"]["provider"]
    return result


def manifest_path(test, specs):
    """Pair abbreviated catalog fixtures with their own operation manifest."""
    path = Path(test.enterContext(tempfile.TemporaryDirectory())) / "manifest.json"
    for row in specs:
        source = row.setdefault("source", {})
        source.setdefault("system", "data.go.kr")
        source.setdefault("url", catalog_url(row["id"]))
        for i, op in enumerate(row["operations"], 1):
            op.setdefault("endpoint", op.get("url", "https://example.org/query"))
            op.setdefault("source", {"system": "data.go.kr", "url": catalog_url(row["id"]),
                                     "raw": {"operation_seq": str(i), "api_type": "REST"}})
    path.write_text(json.dumps(_generate(specs)))
    return path


def bind_registry(manifest_path, registry_path):
    """Bind the fixture to the exact input, including malformed JSON under test."""
    manifest = json.loads(manifest_path.read_bytes())
    registry_bytes(manifest, registry_path.read_bytes())
    manifest_path.write_text(json.dumps(manifest))


def registry_bytes(manifest, rows):
    raw = rows if isinstance(rows, bytes) else json.dumps(rows).encode()
    manifest["source_snapshot"].update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    return raw


def write_rights(path, text, encoding="utf-8"):
    raw = text.encode(encoding)
    path.write_bytes(raw)
    path.with_name(path.name + ".sha256").write_text(hashlib.sha256(raw).hexdigest() + "\n")
    return path


def bound_inputs(test, rows, doc, manifest=None):
    if manifest is None:
        path = manifest_path(test, rows)
    else:
        path = Path(test.enterContext(tempfile.TemporaryDirectory())) / "manifest.json"
        path.write_text(json.dumps(manifest))
    registry = path.with_name("registry.json")
    registry.write_text(json.dumps(rows))
    bind_registry(path, registry)
    rights = None if doc is None else write_rights(path.with_name("rights.json"), json.dumps(doc))
    return path, registry, rights
