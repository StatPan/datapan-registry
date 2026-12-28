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
        "provider": "data.go.kr", "source_url": "", "license_raw": "", "license_url": "",
        "fetch_status": "ok", "is_free": True,
    }
    rows = [defaults | row | {"observed_at": stamp} for row in entries]
    return _build(rows, generated_at=stamp)
