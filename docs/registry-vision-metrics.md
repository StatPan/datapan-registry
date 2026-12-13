# Offline Registry vision metrics

This read-only report implements Registry V1–V3 from the Datapan PM decision
policy, Vision metrics (2026-12-13). It does not poll providers, run a
verification plan, change Registry data, publish, or act as a production gate.

## Run

From a trusted Registry checkout with the necessary Git commits and **existing
local Git LFS objects**, use Python isolated mode. Supply full commit SHAs and
SHA-256 pins from the admitted run/artifact receipts, not hashes obtained from
suspect files. `--revision` is the Registry state being measured, not the
report script revision. `--base-revision` is the canonical row set reconciled
by the shadow run (it may differ from both the producer revision and measured
revision). All times are explicit UTC; use an as-of after these inputs existed.
The maximum committer clock on the first-parent chain is a lower bound on
availability, not an authenticated publication clock. Backdating a promotion
cannot make it available before its parent; a shallow history is rejected.

```sh
uv run --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' \
  python -I scripts/report-registry-vision-metrics.py \
  --as-of "$AS_OF" --revision "$REGISTRY_COMMIT" --base-revision "$SHADOW_BASE_COMMIT" \
  --producer "$PRODUCER_RUN_ID" --list-archive "$COLLECTOR_ZIP" --list-sha256 "$COLLECTOR_SHA256" \
  --shadow "$SHADOW_DIR" --evidence-sha256 "$EVIDENCE_SHA256" \
  --promotion-sha256 "$PROMOTION_DIFF_SHA256" > report.json
```

`--shadow` can also be a ZIP if `--shadow-sha256` is supplied. A directory must
contain `evidence.json`, `promotion-diff.json`, `candidate.registry.json`, and
referenced files in `details/`. The optional `datapan-cli/` checkout in a dry
promotion ZIP is checked for path safety and size, then ignored without reading
its members. The script reads evidence members without extraction and reads only
pinned local Git blobs and LFS objects. It never executes code from a data
archive or a historical revision. Output is deterministic JSON on stdout; a
failed admission exits 1 with a fixed diagnostic on stderr and no report.
Provider responses, endpoints, parameters, local paths, and exception text
are not returned. The IDs and fixed reason codes are intentional audit output.

## Interpretation

- **V1, target 100%:** denominator is the count of distinct exact data.go.kr
  OpenAPI dataset IDs in the admitted, count-matched, non-sampled list. Upstream
  completeness is not independently proven, so the authoritative fraction is
  `null`. The provisional numerator intersects those IDs with exact REST/SOAP
  operation-manifest entries with an endpoint and eligible, successful,
  current contract-bound evidence in the committed projection. An operation
  can qualify without approval to make a new runtime call. LINK metadata alone
  never qualifies. Datasets currently unresolved in shadow are excluded. The
  separate `registered_not_known_failing` figures measure structured registry
  presence, not verification. `shadow_verified_update_list_diff_added_ids`
  counts only the wire action `added` with a verified update; it is not
  evidence-backed daily additions. Updates do not imply new IDs.
- **V2, target ≤24 h:** compare each audited promotion `after` hash to the
  candidate row hash and then to the actual canonical row hash at the supplied Registry commit. Report the count
  not reflected and the oldest `as-of − verified_at` in whole seconds, or
  `null` if none. This is for the supplied verification batch, not a global
  pending ledger. In a partially retried batch, report the known pending count
  separately and leave the complete count and age `null`.
- **V3, target zero listed unverified:** distinct failures grouped by fixed
  reason codes with IDs. Listed records are the V3 catalogue scope. Report
  omitted observations separately; absence is not proof of deletion. Failed
  retries are counted as failures and also shown in the retry queue; unattempted
  retries appear only in the queue. Unsupported preflight rows are not counted
  as detail attempts, and their count remains visible. Unknown reasons are bucketed without
  emitting raw text. Also report evaluated and not-revalidated counts; the
  unverified total is not the entire catalogue minus V1.

## Daily movement

Supply the previous evidence set using the same flags prefixed by `--prior-`
(including its own `--prior-as-of` and `--prior-revision`). Without comparable
inputs, movement is `null`. For adjacent UTC snapshot dates with the same
observed ID set and comparable completed evaluations, two-point movement
reports newly covered and lost IDs separately, net change, and V2/V3 deltas.
A `null` age does not become zero when calculating a delta.

Gross newly covered and aged-out IDs are distinct within the UTC day **through
as-of**, not the two-point net. They require a prior day-opening baseline
(23:59:59 UTC), the same admitted cohort and registered subset, compatible
freshness windows, and an available bounded first-parent history. Each step
binds its projection to its own Registry and manifest; contributing exact
operation contracts must remain unchanged. Unrelated metadata changes alone
do not invalidate the series.
Missing comparability leaves those fields `null`. No addition is inferred
from catalogue updates or from counting the same dataset's operations twice.
