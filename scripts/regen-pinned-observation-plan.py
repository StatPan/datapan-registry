#!/usr/bin/env python3
"""Rebuild the observation plan at its declared revision in a scratch tree."""

from __future__ import annotations

import re
import runpy
import sys
from pathlib import Path


def main() -> int:
    try:
        plan = runpy.run_path(str(Path(__file__).with_name("generate-operation-observation-plan.py")))
        root = plan["ROOT"]
        previous = plan["load_json"](plan["INDEX_PATH"])
        revision = previous.get("registry_revision")
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("observation-plan index must declare a full pinned source revision")
        index, outputs = plan["build"](root, revision)
        plan["verify_source_revision"](index, root)
        for stale in (root / "reports/operation-observation-plan/shards").glob("*.json"):
            if stale.relative_to(root).as_posix() not in outputs:
                stale.unlink()
        for relative, data in outputs.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        print(f"wrote pinned operation observation plan ({len(outputs)} artifacts)")
        return 0
    except (OSError, ValueError) as exc:
        print(f"FAIL pinned operation observation plan: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
