# Dataset-first runtime freshness preview

`generate-runtime-freshness-offline-batch.py` is a local planning tool. It does
not read credentials, contact providers, execute the CLI verifier, or produce
admissible runtime evidence. It does not replace the legacy batch generator,
whose exact bytes are pinned by historical re-proof (#994).

For each `--shard-index` from 0 to 7, use the same immutable inputs, seed, and
batch settings, and a different output directory:

```sh
uv run --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' python \
  scripts/generate-runtime-freshness-offline-batch.py generate \
  --queue reports/runtime-freshness-queue.json \
  --registry data/data-go-kr.registry.json \
  --operation-manifest reports/data-go-kr/operation-manifest.json \
  --rotation-seed 169 --shard-index 0 --shard-count 8 --batch-size 100 \
  --output-dir .datapan/offline-preview/shard-0
```

Use `check` in place of `generate` with the same arguments to rederive the
artifacts and require exact byte equality without rewriting anything. Missing
or altered receipts, plans, or temporary registries fail the check. Generation
expects a new shard directory and never overwrites prior output.

- `registry.json` is a projection of the original registry: it retains exact
  dataset metadata and selected operation records without adding defaults.
- `batch-plan.json` is the existing v1 batch schema and includes a binding for
  every selected operation. `offset`, `eligible_operations`, and `wrapped`
  describe the **ordered eligible cohort**, not the legacy source queue.
- `selector-receipt.json` is required for this offline preview. It identifies
  `dataset-first-callable.v1` and binds the ordered cohort (SHA-256 of the
  canonical JSON array of ordered identities), original queue/registry/manifest
  bytes, seed and shard settings, and exact plan/temporary-registry bytes. It
  explicitly marks execution as unauthorized. Keep it alongside the other files.

The existing #980 consolidator can check the v1 plans against synthetic shard
results in tests. That demonstrates format and membership compatibility, not
runtime authorization, a credential check, or proof of successful upstream calls.

## Future adapter (#978)

A reviewed adapter can use the same `generate`, then `check`, commands for each
shard, verify one shared cohort/input digest and exactly one receipt per shard,
and pass `registry.json` to the separately authorized verifier while keeping the
exact `batch-plan.json` for consolidation. Before execution, the adapter must
independently validate execution authorization under its own reviewed policy and
arrange cross-shard serialization per host. The verifier must serialize every
physical attempt per host (including retries), wait at least one second between
request starts, reject redirects, and stop on sustained provider or HTTP
throttling while honoring `Retry-After`. Before evidence admission, a new
producer/re-proof policy must explicitly recognize this entrypoint and receipt
format and bind the receipts and original snapshots to the run. Do not route
these artifacts through the historical producer or its re-proof contract. No
workflow currently uses this entrypoint.
