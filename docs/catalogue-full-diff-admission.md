# Catalogue full-diff admission boundary

[Registry #592](https://github.com/StatPan/datapan-registry/issues/592) owns the
authoritative catalogue full-diff admission decision. The Data producer is the
only current full-diff evidence producer. Authentication belongs at the producer
boundary; Registry preflight neither handles authentication nor changes how the
producer authenticates. A successful preflight is **not** evidence of a
collection, approval to publish, or release admission.

## Offline preflight, before collection

Run the following from a **trusted local Registry checkout**, with the approved
commit and its blobs already in the local Git object store. The candidate root
must contain the raw `manifest.json`, raw `policy/release-receipt-admission.json`,
and materialized `data/data-go-kr.registry.json` from that revision. A
registry pointer is not a substitute for the materialized source. Supply the local
pagination declaration for the intended collection, not a receipt or an
observation result.

```sh
uv run --offline --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' python \
  scripts/precheck-catalogue-full-diff.py \
  --registry-revision dce8f2c73008fea5500e9604a2a6b39db13aa659 \
  --candidate-root /path/to/local/candidate \
  --declaration /path/to/local/pagination-declaration.json
```

The revision must be exactly the approved full SHA; a branch, shortened SHA, or
candidate-supplied assertion does not establish trust. The preflight compares
manifest and policy bytes to the committed blobs, and verifies the source's
actual size and SHA-256 against both the manifest entry and committed registry
pointer. The target-list binding comes only from the commit, not from an
alternate file in the candidate root. Git transports are disabled; there is no
provider access, endpoint override, credential handling, or artifact output.

The accepted `datapan.data-go-kr-catalog-pagination.v1` declaration names the
committed `reports/data-go-kr/runtime-candidates.json` by its exact SHA-256 and
selects `data-go-kr-open-data-list`. Only the approved pagination and resource
bounds are accepted: start at page 1, 100 requested rows per page, at most 400
pages per pass, with `scope` exactly `{"filters": {}, "active_only": false}`.
Bounds are stop conditions, **not** proof of completion. Missing fields,
filters, active-only coverage, single-page or other subsets, endpoint overrides,
and extra result claims fail closed. A
`datapan.data-go-kr-catalog-page-bootstrap.v1` result is a sample and remains
ineligible even when relabeled as a successful collection or accompanied by a
matching digest or count.

## What Registry can admit after collection

The full producer compares **two complete, unfiltered walks of the declared
source**. This is not an upstream snapshot (the source may change during a
walk), a diff since the last Registry release, or a claim about a universe
outside the declared source. A partial, failed, or invalid walk is not eligible.
A digest or count binds or describes supplied bytes; it does not prove that a
producer traversed the complete declared source.

The separate strict release validator still requires the immutable producer
receipt and exact redacted candidate and full-diff bytes, a verified Health live
receipt, native Registry manifest validation, and the existing freshness,
redaction, and binding checks. It checks the whole diff against the bound
catalogue inputs; a bounded summary cannot replace the full diff. A preflight
pass does not replace any of those checks, and this change does not wire a live
workflow or alter admission or publication policy.
