# Public dataset reuse inputs v1

Read the [index](synthetic-area-counts/index.json) and the corresponding
`<dataset>/<version>.json` files from **one pinned Git commit**. This repository
path is the distribution surface, not a release manifest asset. The first
example is synthetic only. No provider rows or redistribution grants are included.

## Resolve the pair

1. Require `schema_version: datapan.dataset-reuse.v1` and the intended `dataset`.
   Select `baseline` and a requested candidate from the `sha256` map, not by
   sorting versions. Verify SHA-256 over each file's exact bytes against the
   trusted index before decoding UTF-8 JSON. Reject missing files, digest or
   identity mismatches, and malformed inputs; never fall back to latest.
2. Each file uses the [input schema](dataset.v1.schema.json). `dataset` and
   `version` must match directory and filename. `required` and `optional` map
   distinct, case-sensitive field names to `string` or `integer` without coercion.
   `baseline_required` must equal the baseline's `required` map. The baseline
   projection consists of precisely these fields. Keep one consumer build and
   one pinned baseline for both comparisons.
3. Compare declarations before projecting rows. Return `incompatible` with
   `missing_required` (sorted baseline keys no longer required, including
   demotions), or, if none are missing, `type_changed` (sorted required keys
   with changed types). Never replace a missing field with zero or null.
4. For compatible declarations, read candidate `rows` in input order. Check
   every required value, optional values when present, and reject undeclared
   fields. Invalid data is an input error, not a missing declaration. Return
   `compatible` with the projection of actual candidate values, not baseline
   constants. Registry validates published inputs against their own versions;
   consumer software owns the comparison and output.

## Contract examples

Use [1.0.0](synthetic-area-counts/1.0.0.json) (`area:string`, `count:integer`)
as baseline for each case. Inputs contain no expected answers.

- A: [1.1.0](synthetic-area-counts/1.1.0.json) adds optional `unit:string`.
  `{"status":"compatible","projection":[{"area":"A","count":17}]}`
- B: [2.0.0](synthetic-area-counts/2.0.0.json) removes `count`.
  `{"status":"incompatible","missing_required":["count"]}`

Published versions are append-only. Add a new file and digest for a change;
never replace an existing pair. A new baseline requires a new contract series.
The index detects drift against a trusted revision, not replacement of both
files and index by an untrusted publisher.

```sh
uv run --no-project --python 3.12 --with jsonschema python scripts/validate_dataset_reuse.py
uv run --no-project --python 3.12 --with jsonschema python -m unittest tests/test_dataset_reuse.py
```

The tests exercise a reference reader, not a CLI installation. Neither these
checks nor the release consumer compatibility report measures external adoption.
