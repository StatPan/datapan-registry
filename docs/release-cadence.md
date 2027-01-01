# Release Cadence

`datapan-registry` releases should be boring, repeatable, and evidence-first.

Release work should follow the standardization milestones in
`docs/registry-standardization-blueprint.md`; generated artifact updates should
identify which measured gap they reduce.
Release PRs should also satisfy `docs/registry-governance-policy.md`, including
warning handling and generated-artifact rules.

## Inputs

- A current `datapan-cli` build.
- A data.go.kr API key available to the CLI environment.
- The previous released registry when available, usually extracted under
  `.datapan/previous/` from the last GitHub Release asset.

## Draft

Generate a release draft from the `datapan-registry` checkout:

```bash
datapan catalog update data-go-kr --registry data/data-go-kr.registry.json --apply --backup --diff-limit 0 --json
datapan catalog release draft --registry data/data-go-kr.registry.json --previous-registry .datapan/previous/data-go-kr.registry.json --verification reports/latest-verification.json --output-dir . --provider-limit 0 --json
```

When there is no previous release yet, omit `--previous-registry`.

## Verify

Every release must pass:

```bash
python scripts/refresh-release-ledger-evidence.py --write
python scripts/refresh-release-ledger-evidence.py --check
python scripts/generate-release-assembly-receipt.py
python scripts/generate-release-assembly-receipt.py --check
datapan catalog release verify --manifest manifest.json --output reports/latest-release-verification.json --json
datapan catalog release readiness --manifest manifest.json --output reports/latest-release-readiness.json --json
python scripts/validate-release-receipt-boundary.py
```

`scripts/refresh-release-ledger-evidence.py --write` is the default local
refresh command for checked-in release-ledger evidence. It reruns the existing
schema, manifest, source, credential-boundary, impact, compatibility, goal, and
assembly generators until their check commands converge or a bounded iteration
limit fails with the stale command that still needs attention. The command is
secret-free: it does not run credentialed collection and does not check in local
runtime session or review-plan handoff files.

`reports/release-assembly-receipt.json` is the operator-facing assembly receipt
for the current checkout. It binds the release assembly phases for canonical
registry materialization, schema sync, manifest digest sync, source contracts,
source runtime evidence, source runtime remediation mapping, error/action
routing, downstream impact, consumer compatibility, verification/readiness
receipts, shard archive evidence, release zip packaging, and goal completion
audit checks. The `--check` mode validates
the receipt against `schemas/datapan.release-assembly-receipt.v1.schema.json`
and fails if the receipt drifts from the `Verify registry release` or
`Draft registry release` workflow command fragments.

`reports/latest-release-verification.json` and
`reports/latest-release-readiness.json` are manifest-derived receipts. Refresh
them from the selected `manifest.json` with the two `datapan catalog release`
commands above, after manifest-bound release evidence has been regenerated and
`manifest.json` has been updated. They are not listed in `manifest.json`
because they are receipts produced by validating that manifest, not independent
source artifacts that the manifest must checksum. CI writes the current-checkout
or selected-manifest equivalents under `.datapan/ci/` so workflow evidence can
verify the same command path without rewriting the checked-in receipt files.

## Immutable Receipt Admission Foundation

`schemas/datapan.release-receipt-admission.v1.schema.json` defines the
Registry-side, offline admission boundary for immutable producer receipts. A
receipt is bound to a producer commit and producer-receipt digest plus the
selected Registry manifest, source-registry, and admission-policy digests. Its
`receipt_digest` is SHA-256 over canonical JSON with that field omitted, so it
does not self-reference. The separately supplied producer artifact root is
required at admission: aggregate and shard files are resolved below that root,
byte-checked against declared SHA-256 values, and cannot escape via path
traversal or symlinks. The explicit admission time applies producer-kind
freshness limits and rejects future receipts.

Validate the historical contract fixtures in standalone diagnostic mode,
without a provider call, publication, or Datapan CLI checkout. These fixtures
are not strict release evidence:

```bash
python3 scripts/validate-release-admission-receipts.py \
  --manifest tests/fixtures/release-admission/manifest.json \
  --check-manifest-artifacts \
  --admission-time 2026-07-22T00:05:00Z \
  --producer-artifact-root StatPan/datapan-data=tests/fixtures/release-admission/producer-artifacts/datapan-data \
  --producer-artifact-root StatPan/datapan-health=tests/fixtures/release-admission/producer-artifacts/datapan-health \
  tests/fixtures/release-admission/catalog-observation.json \
  tests/fixtures/release-admission/health-live-observation.json
```

The `runtime_freshness_shard` kind is exclusively for the rotating eight-shard
freshness run. It requires one immutable producer revision, one Registry
manifest/source/policy binding, all shard indexes 0 through 7, batch size at
most 100, parallelism at most 2, and per-operation timeout at most 20 seconds.
Its Health aggregate and selected shard artifact are byte-bound to the outer
Registry envelope. A partial aggregate (`receipt_available=false` for any
shard) cannot synthesize an outer receipt and fails completeness. It does not
admit or replace Health canary observations. This is a contract foundation
only; the current external-checkout guard remains in force until later
producer, workflow-cutover, and rollback evidence is proven.

`health_live_observation` is a separate pre-publication release input. It
binds one complete, redacted Health bounded-observation aggregate as both the
primary producer artifact and aggregate artifact, and is fresh for at most 600
seconds at the caller-owned admission time. Admission independently checks the
aggregate completion and every complete shard's `observed_at` against that same
clock; a freshly stamped outer envelope cannot rewrap stale or future Health
evidence. It retains the same eight-shard
bounded execution limits but is not interchangeable with a
`runtime_freshness_shard`. A pre-publication caller must use
`--require-pre-publication`, which admits exactly one Data catalog observation
and one Health live observation, and rejects generic rotating-shard and CLI
consumer receipts. Use the already downloaded observed producer bundles and
exact Registry candidate checkout. Run from its root so the manifest and policy
paths match the envelopes. Set `ADMISSION_TIME` to the caller-owned RFC3339 time:

```bash
python3 scripts/validate-release-admission-receipts.py \
  --manifest manifest.json \
  --require-pre-publication \
  --admission-time "$ADMISSION_TIME" \
  --producer-artifact-root StatPan/datapan-data=/path/to/data-bundle \
  --producer-artifact-root StatPan/datapan-health=/path/to/health-bundle \
  --data-candidate-path candidate.json \
  --data-full-diff-path full-diff.json \
  /path/to/data-bundle/catalog-admission.json \
  /path/to/health-live-observation-envelope.json
```

Strict mode verifies the manifest's native artifacts and requires Data's
`datapan.data-go-kr-redacted-catalog-candidate.v1` candidate and full diff, not
a fixture candidate. Both catalog snapshots must be nonempty, but the diff may
contain zero changes. Candidate records contain only sorted, unique SHA-256
keys and catalog fingerprints. The full diff uses the same redacted keys; admission
checks the full list against the counts and bounded summary, and reverses each
material change to verify the canonical previous candidate digest. A
`no_change` receipt requires identical previous and current candidate digests.
The artifact paths are relative to the Data bundle root. No receipt packet
authorizes publication by itself.

## Post-publication CLI Receipt Admission

Publication is separate from pre-publication producer admission. Once the
Registry operator has independently and anonymously verified an immutable
public pointer, a caller may validate a redacted CLI observation package with:

```bash
python3 scripts/validate-post-publication-admission.py \
  --admission-time 2026-08-05T00:10:00Z \
  tests/fixtures/post-publication-admission/accepted.json
```

This Registry-only command does not publish, fetch a public endpoint, install
the CLI, execute a provider call, or access credentials. It proves only that
already-observed redacted evidence is coherent at the caller-owned time. The
anonymous verification must be strictly earlier than the CLI observation and
both must be no older than 600 seconds. They must bind exactly the same pointer digest,
payload revision, payload-manifest digest, and Registry revision, manifest,
source, and policy digests. A verified observation requires install, doctor,
and journey receipts from one immutable CLI revision.

If that CLI observation fails, the package is valid only as either an observed
rollback to a distinct prior pointer and payload, followed by a separately
supplied anonymous-verification receipt for that prior pointer and then a
verified recovery CLI observation, or an explicit `manual_hold`. Supply that
receipt root with `--evidence-root`; its referenced bytes and redacted contract
are verified before they bind recovery. Every transition is strictly ordered;
equal timestamps are rejected. The prior binding cannot be a self-asserted
hash in the rollback record. The validator returns status 2 for
`manual_hold`; it is an honest terminal record, not a successful consumer gate
or an unlock for later publication work.

## Guarded GitHub Draft

Maintainers may use the `Draft registry release` GitHub Actions workflow when
they want a repeatable, reviewable release draft without publishing anything.
The workflow is manually triggered with `workflow_dispatch` and has two modes:

- `verify-only`: verify the checked-in `manifest.json` and readiness reports.
- `draft-local`: generate a draft under `.datapan/draft/` from the checked-in
  registry and verification evidence, then verify that draft manifest.

The workflow uploads `.datapan/draft/` and `.datapan/ci/` as workflow artifacts.
When `include_shard_archive` is enabled, it also generates
`.datapan/release-assets/data-go-kr-shards.tar.gz` from the materialized
canonical registry, validates the shard inventory, checks the archive shape,
and verifies that the shard archive references the same canonical registry as
the generated `.datapan/release-assets/datapan-registry-snapshot.zip`. It does
not push commits, create tags, publish GitHub Releases, attach assets, or
capture provider credentials. Use local generation when updating upstream
catalog data or when provider API credentials are required. Use the guarded
GitHub draft when the registry artifact is already present and the release
operator wants Actions-based verification before committing, tagging, or
manually attaching release assets.

## Canonical Hugging Face Distribution

GitHub source and Release assets remain explicit compatibility surfaces, but
the canonical large Registry distribution is
`StatPan/datapan-registry` on Hugging Face. Publication is two phase:

1. Materialize and validate the Registry against `manifest.json`.
2. Stage every manifest-bound artifact plus the validated shard inventory and
   archive.
3. Upload that payload without Git or Git LFS and retain the returned commit
   SHA.
4. Generate `release/distribution-manifest.json` naming that immutable payload
   commit and binding every path by bytes and SHA-256.
5. Upload the pointer manifest in a second commit.
6. Clear `HF_TOKEN` and anonymously download every artifact from the payload
   commit to verify the public receipt.

The manual `Publish Hugging Face Registry distribution` workflow implements
this sequence. A missing token stops before publication. A missing artifact,
mutable or malformed revision, byte mismatch, checksum mismatch, upload
failure, or anonymous verification failure prevents a successful publication
receipt. Registry readiness and goal completion must not treat a staged-only
run as public distribution evidence.

The repository also runs `.github/workflows/verify-release.yml` on pushes, pull
requests, manual dispatches, `v*` tags, and a weekly scheduled release-health
check. That workflow:

- checks out `datapan-registry` without fetching Git LFS and materializes the
  manifest-bound canonical registry from the immutable public mirror;
- checks that `data/data-go-kr.registry.json` is the full materialized file,
  not only the committed registry pointer;
- checks out `StatPan/datapan-cli`;
- rereads provider-specific verification reports and regenerates bounded
  summaries for qnet, epost, ekape, emuseum, forest, folk, garak, airport,
  andong, culture, data-gg, happysd, i815, jeonju, gblib, geoje, gwanak,
  humetro, itfind, korad, kpx, lh-ebid, mafra, myhome, naqs, ncpms, nfqs, nongsaro,
  oneclick-law, pqis, seoul-bus, seoul-open-data, sisul, tour, uiryeong,
  ulsan, work24, and the merged latest report;
- regenerates and validates `reports/error-action-routing-rollup.json` from
  checked-in source error-action catalogs so provider failures remain routed to
  bounded release, documentation, or adapter work; the checked-in data.go.kr
  error action catalog is also manifest-bound with kind `error_action_catalog`
  and verified through manifest staging instead of a distribution `--extra`
  override;
- runs `catalog release verify`;
- runs `catalog release readiness`;
- packages the current checkout as
  `.datapan/release-assets/datapan-registry-snapshot.zip`, checks the zip
  inventory and checksums, serves it locally, and installs it with
  `datapan catalog install datapan-registry --url ...`;
- checks that the installed current checkout registry has the same byte count
  and sha256 as the canonical registry artifact inside the packaged zip;
- runs `datapan doctor --json` against the installed current checkout registry;
- checks that the README Current Snapshot matches the generated coverage,
  provider-index, and verification-summary artifacts;
- installs the latest GitHub Release zip with
  `datapan catalog install datapan-registry`;
- validates the install JSON with
  `scripts/check-shard-aware-install-smoke.py` for both the current checkout
  zip and the latest public release, recording schema-validated evidence for
  either validated shard metadata or canonical monolith fallback in
  `current-release-install-smoke.json` and `latest-release-install-smoke.json`;
- validates the doctor JSON with `scripts/check-release-doctor-smoke.py` for
  both current checkout and latest public release installs, including matching
  doctor registry path and spec count against the install JSON in
  `current-release-doctor-smoke.json` and `latest-release-doctor-smoke.json`;
- rolls those four install/doctor smoke summaries into
  `release-health-rollup.json`, a schema-validated top-level verdict that
  checks provider, registry path, spec count, doctor install cross-check, and
  current-vs-latest release zip evidence invariants;

## Scheduled upstream observation

`.github/workflows/credential-runtime-collection.yml` runs a separate bounded
credential observation every Wednesday at 19:17 UTC (Thursday 04:17 KST).
Scheduled events resolve explicitly to `collect`; manual dispatch keeps the
`preflight`/`collect` choice. The run collects only sources whose repository
secret is present, skips missing sources such as Seoul without suppressing the
other receipts, and uploads staged redacted evidence for 14 days. It never
promotes a receipt or writes reviewed evidence; promotion remains an explicit
human-review operation. These observations are the recurring input to the
freshness and recovery cycle in #483.

`.github/workflows/upstream-catalog-refresh.yml` runs the operation-denominator
source importer on the cadence declared in `policy/source-refresh.json`. It
always operates as a dry run: the current manifest-bound registry is the
baseline, the imported registry is an ephemeral candidate, and no tag, release,
registry commit, or public asset is written. Successful observations produce a
schema-validated deterministic full diff and classify the result as
`no_change` or `material_change`. Import, credential, and upstream failures
produce `collection_failure` evidence with no diff summary, so a failed
observation can never masquerade as zero drift.

Every run uploads the candidate snapshot when available, catalog diff,
`upstream-refresh-evidence.json`, and a stable-key
`upstream-refresh-work-packet.json`. Material drift is routed to human review;
publication remains false until release manifest verification, readiness, and
consumer compatibility gates run through the existing release workflow.

The canonical update path is `catalogue-reconcile-shadow` →
`catalogue-verified-promotion` → `huggingface-distribution` →
`canonical-update-publication-ack`. The hourly catalogue observation watchdog
remains independent of the promotion chain.

For offline review of a successful observation, compose a candidate from the
manifest-bound baseline and the exact candidate/diff/evidence artifact set:

```bash
python scripts/compose-upstream-catalogue-candidate.py \
  --baseline /path/to/materialized-data-go-kr.registry.json \
  --candidate /path/to/candidate.registry.json \
  --diff /path/to/catalog-diff.json \
  --refresh-evidence /path/to/upstream-refresh-evidence.json \
  --producer-run-id 1234567890 \
  --producer-run-url https://github.com/StatPan/datapan-registry/actions/runs/1234567890 \
  --expected-baseline-sha256 <baseline-sha256> \
  --expected-candidate-sha256 <candidate-sha256> \
  --expected-diff-sha256 <diff-sha256> \
  --output-dir /tmp/catalogue-composition-1234567890
```

The command makes no provider calls and never writes the canonical registry.
It verifies that the refresh receipt, candidate, and full diff belong together,
then applies only source-backed row changes that pass identity and provenance
checks. `composed-candidate.registry.json` starts from the baseline and keeps
every pending or quarantined baseline row intact; `ready-scope.registry.json`
contains only admitted row changes. A new LINK API without operation evidence
stays out of both outputs, a changed LINK guide keeps the old baseline row
whole until matching detail evidence is supplied with `--enrichment-evidence`,
and absent APIs stay in the baseline with an authoritative-deletion-evidence
queue item. The original producer candidate remains immutable and its digest
is retained in the receipt.

Each LINK enrichment record binds its operations to the canonical detail page
derived from the numeric API id (`https://www.data.go.kr/data/<id>/openapi.do`),
the fetched page-byte digest, observation time, extractor revision, and the
original candidate's source and nullable guide fingerprints. The effective URL
must remain that exact page URL; redirects to other hosts or paths are rejected.
An observed guide URL and its digest are recorded separately from the producer
candidate's guide fingerprint, so a missing candidate guide can be represented
without fabricating source metadata. Prior composed operations may be retained
only when their source URL is that same derived detail page and their source
metadata still matches the API row; this preserves provenance without treating
old detail evidence as current evidence.

The output directory is an atomic review bundle containing a semantic diff,
regeneration queue, quarantine list, and `composition-receipt.json`. The
receipt binds input and output hashes, reports the exact admitted, pending, and
quarantined API identities, and always sets `full_scope_fresh` and
`publication_allowed` to false. `ready_scoped` means a safe subset changed; it
does not mean the full upstream snapshot is complete or publishable. Re-running
with identical inputs and producer run identity is a byte-identical no-op.

- regenerates and validates `reports/release-consumer-compatibility.json`, the
  manifest-bound downstream compatibility matrix that keeps the canonical
  registry path required, release-health evidence named, shard install fields
  tied to the rollup, and shard assets optional until shard-preferred monolith
  fallback is proven downstream. The report also names the required manifest
  evidence contracts for source contracts, source runtime evidence, source
  runtime remediation, error/action routing, downstream impact, source reference
  drift, and source report inventory, and validation checks their bytes and
  sha256 values against `manifest.json`;
- regenerates and validates `reports/source-contract-rollup.json`, the
  manifest-bound upstream contract rollup that records checked-in source
  profile checksums plus provider status, auth, request, response, runtime, and
  promotion constraints;
- validates `reports/source-runtime-evidence-rollup.json` and its generated
  `docs/source-runtime-readiness.md` view, with the rollup manifest-bound so
  source runtime plan inputs, blockers, warnings, and zero-evidence sources are
  checksum-verifiable release evidence;
- regenerates and validates `reports/source-runtime-remediation-map.json`, the
  manifest-bound source-by-source map that routes runtime blockers and warnings
  to resolved status, manual-review release boundaries, or follow-up work before
  consumer compatibility can consume the risk state;
- validates `reports/source-report-inventory.json`, the manifest-bound
  inventory of source-scoped reports whose entries carry bytes and sha256 so
  nested source evidence can be checked without listing every source report in
  the top-level manifest. The inventory also reports which schema-backed source
  reports are indexed in `schemas/index.json` and which still need schema
  promotion work;
- regenerates and validates `reports/registry-impact-plan.json`, the
  manifest-bound downstream impact rollup that preserves client/server action
  hints, manual-review flags, and no-action boundaries for consumers. The
  rollup also records release evidence inputs for error/action routing, source
  report inventory, and the validator checks the consumer compatibility
  downstream impact contract so impact state cannot drift away from the evidence
  consumers use;
- validates top-level schema-backed report manifest coverage with
  `scripts/validate-release-report-artifacts.py`, so new release reports cannot
  stay outside `manifest.json` or carry stale schema, bytes, or sha256 metadata
  unless they are explicit manifest-derived verification/readiness receipts;
  it also verifies that `reports/data-go-kr/error-action-catalog.json` is
  manifest-bound with kind `error_action_catalog` and its exact schema, bytes,
  and sha256;
- checks non-schema manifest artifact bytes and sha256 with
  `scripts/sync-release-manifest-artifacts.py --check`, keeping checked-in
  report digests reproducible instead of hand-maintained during release
  assembly;
- validates `docs/release-ledger-ownership.json` with
  `scripts/validate-release-ledger-ownership.py`, so every manifest artifact
  kind has an explicit release owner, generator/check path, package
  relationship, schema relationship, and exemption boundary;
- uploads current-checkout install and doctor JSON plus latest-public-release
  install and doctor JSON reports as release-health evidence.

The release-health rollup is generated only after all four smoke summaries are
present and schema-valid:

```bash
python scripts/generate-release-health-rollup.py \
  --current-install .datapan/ci/current-release-install-smoke.json \
  --current-doctor .datapan/ci/current-release-doctor-smoke.json \
  --latest-install .datapan/ci/latest-release-install-smoke.json \
  --latest-doctor .datapan/ci/latest-release-doctor-smoke.json \
  --output .datapan/ci/release-health-rollup.json
python scripts/validate-release-health-rollups.py \
  --schema schemas/datapan.release-health-rollup.v1.schema.json \
  .datapan/ci/release-health-rollup.json
```

`reports/release-consumer-compatibility.json` records that same rollup generation
contract under `release_health_evidence.rollup_generation_contract`, and
`scripts/validate-release-consumer-compatibility.py` checks the report, schema,
source runtime remediation map, and `.github/workflows/verify-release.yml` stay
aligned with those inputs.

Recommended evidence before tagging:

```bash
datapan catalog verify --registry data/data-go-kr.registry.json --limit 100 --output reports/latest-verification.json --json
datapan catalog verify summary --input reports/latest-verification.json --output reports/latest-verification-summary.json --json
python scripts/generate-safetydata-operation-candidates.py
python scripts/generate-safetydata-registry-patches.py
python scripts/generate-source-report-inventory.py
python scripts/generate-source-contract-rollup.py
python scripts/generate-source-runtime-readiness.py
python scripts/generate-error-action-routing-rollup.py
python scripts/sync-release-schema-artifacts.py --write
python scripts/sync-release-manifest-artifacts.py --write
python scripts/validate-release-ledger-ownership.py
```

Scheduled runtime-freshness artifacts must cross the sanitized two-file receipt
boundary before they can update checked-in evidence. The producer requires
exactly one result for every planned identity across contiguous shard indexes
`0` through `7`, maps each result back to its canonical batch-plan
`identity_key`, and binds equal planned/reported identity-set counts and
SHA-256 digests into the run receipt. Preview the exact status delta first; the
importer recomputes the reported identity-set digest, verifies exact equality
with the planned set, verifies the receipt byte count and report SHA-256,
rejects request/credential-shaped fields, and skips results already present
verbatim:

```bash
python3 scripts/import-runtime-freshness-run.py \
  --report /path/to/consolidated/verification.json \
  --receipt /path/to/consolidated/run-receipt.json \
  --datapan-command datapan \
  --dry-run
```

After reviewing that bounded proposal, replace `--dry-run` with `--apply`.
Apply mode writes `reports/latest-verification.json` and the untruncated
`reports/latest-verification-summary.json` only after sanitization, report and
identity-set digests, exact plan/result identity equality, count
reconciliation, merge, and summary generation all succeed. Batch-plan files,
raw request URLs, response bodies, and credentials never cross the sanitized
two-file import boundary. Regenerate runtime-evidence growth,
freshness/recovery outputs, README snapshot, and the release-ledger fixed point
in the same ticket before publishing. The scheduled importer writes a
run-indexed admission under `reports/runtime-freshness-import-admissions/` for
both `imported` and first-observed `no_change` outcomes. That admission binds
the producer repository, revision, workflow run, sanitized artifact and run
receipt digests, recovery receipt, selected identity-set digest, and exact
before/selected/after status arithmetic.

The import workflow writes an immutable content proof under
`reports/runtime-freshness-import-proofs/<run_id>.json` in the same commit as
its admission and recovery receipt. It binds the exact producer attempt,
artifact digest, receipt/admission bytes, and candidate parent. The workflow
never pushes `main`, never calls the legacy direct lander, and never deletes the
candidate branch. It pushes the candidate commit to the content-addressed
`automation/runtime-freshness-verified/<head>` branch, retains that immutable
candidate, and opens at most one linked tracking issue and one candidate PR
whose body carries `Closes #<issue>`. The tracking issue and PR carry a durable
sanitized observation receipt (admission, proof, and import receipt digests and
metadata) with the candidate diff SHA-256 and changed-file numstat. Unchanged
or byte-identical already-admitted inputs create no request; a closed-unmerged
(denied) request fails closed without a `main` write.

Retries reuse an existing open request only after strict validation: the PR and
tracking issue must be owned by the trusted `github-actions[bot]` bot, the PR
must explicitly bind the same repository on both head and base sides, the
tracking issue must be a genuine open issue rather than a PR with the managed
`type:task` and `status:in-review` labels and a Gira-ready body, the PR
head/base branch and SHAs must equal the exact prepared candidate, the
candidate branch must actually resolve to that head on the remote, the PR must
have exactly one closing link to that bot-owned issue, and both bodies must
carry the matching receipt/diff records. The generated tracking issue includes
Gira's structured sections — `Goal`, `Scope`, `Acceptance Criteria`, `Expected
Delivery`, `Expected Evidence`, and `Doctor Impact` — with concrete acceptance
items so Gira reports ready instead of `needs_refinement`/`refine_ticket`, and
its review guidance includes the executable `gira ticket review --repo
StatPan/datapan-registry --ticket <TICKET> --json` `request_review` command. A
legitimate but stale or mismatched open request is never silently reused or
dispatched. The importer fails closed with an actionable recovery path: review
and close the stale PR (and optionally its tracking issue), then start a NEW
`Runtime freshness verification` producer run with a different run ID and run
the import for that new run ID against current main. The same run ID must not
be retried: a closed-unmerged request remains rejected and is never silently
overridden. Tracking-issue lookup is keyed by run ID, so the old issue does not
block a new producer run. PR and issue history is read through bounded complete
pagination (100 per page, up to 50 pages or 5,000 rows), requesting increasing
page numbers until a short page so older closed, open, stale, and
partial-retry requests are found even when more than 100 newer records exist.
Every row must carry a positive numeric `number`, and duplicate row numbers
across pages are rejected as `freshness_list_row_duplicate` to detect shifting
pages. Malformed pages, invalid row numbers, or exceeding the page cap fail
closed instead of treating the newest 100 rows as complete. The importer
rechecks the remote `main` tip before exact-check dispatch and after candidate
branch, issue, and PR writes; partial failures resume on retry without
duplicating requests or dispatching against stale or tampered state.

The candidate branch is handed to exact verification once: the workflow
explicitly dispatches `verify-release.yml` for the exact candidate head (using
workflow dispatch because `GITHUB_TOKEN` pushes and PRs suppress normal trigger
workflows) and observes one exact verification state without polling. Pending
verification keeps the immutable candidate available and reports
`pending-review`; failed verification fails closed. Request review through Gira's
reviewer handoff, whose `request_review` next action renders the linked PR
review packet, before the independent merge gate. Independent review and
`gira ticket finish` are required before merge; the import workflow never
enables auto-merge or merges the PR. A native approval alone is insufficient:
run the repository-local recorded-review gate with pinned inputs before the
pinned Gira finish apply, in this order:

```bash
gira ticket review --repo StatPan/datapan-registry --ticket <TICKET> --json
uv run --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' python scripts/local-reviewer.py verify-merge --repo StatPan/datapan-registry --pr <PR> --head-sha <head>
gira ticket finish <TICKET> --repo StatPan/datapan-registry --expect-head <head> --dry-run
gira ticket finish <TICKET> --repo StatPan/datapan-registry --expect-head <head> --apply
```

Pin `--repo`, `--pr`, and `--head-sha` for `verify-merge` (and `--evidence
<reviewer-evidence.json>` when retained) to the reviewed head; do not proceed to
`--apply` unless `verify-merge` reports `APPROVED`. A denied, stale, unreviewed,
or failed candidate cannot land. A byte-identical replay of an admitted run is
a no-op; reusing its run ID with different bytes fails. Historical PR
attestations remain readable under their original contract.

To replay a successful `main` producer run with a retained consolidated artifact:

```bash
gh workflow run runtime-freshness-import.yml --ref main -f producer_run_id=<run_id>
```

For multiple replays, wait for each import to complete before dispatching the
next; GitHub Actions concurrency keeps at most one pending import.

Historical manual-review decisions remain historical records; they do not
automatically approve a changed source snapshot or changed operation risk.
Evaluate effective current approval independently against the current source,
operation contract, and applicable expiry and semantic policy. Until the #661
semantic and expiry repair has passed, do not rebind an artifact-only manual
acceptance to changed source or risk. Runtime evidence projection does not
replace the #592 release-admission and publication gates, and cannot authorize
canonical or Hugging Face publication by itself.

Run runtime verification in bounded institution-scoped batches with `--org`,
then merge and summarize the verified results:

```bash
datapan catalog verify --registry data/data-go-kr.registry.json --org 행정안전부 --kind data_go_kr_gateway --limit 100 --timeout 20s --output reports/data-go-kr/mois-verification.json --json
datapan catalog verify merge --input reports/latest-verification.json --input reports/data-go-kr/mois-verification.json --output reports/latest-verification.json --json
datapan catalog verify summary --input reports/latest-verification.json --output reports/latest-verification-summary.json --json
```

Gateway verification requires a data.go.kr service key in
the local or CI environment; without it, the same command can only produce
`missing_auth` boundary evidence and should not replace live runtime evidence.

The `Institution runtime verification` workflow can run the same batch from
GitHub Actions with repository secrets. Dispatch it with `organization`,
`kind`, `limit`, and `timeout` inputs; it defaults to `행정안전부`,
`data_go_kr_gateway`, `100`, and `20s`. The workflow requires either the
`DATAPAN_DATA_GO_KR_KEY`, `DATA_PORTAL_API_KEY`, or
`DATA_GO_KR_SERVICE_KEY` secret, excludes `reports/latest-verification.json`,
and uploads the verification report, summary, command, stdout, exit code, and
non-secret metadata as an artifact. After inspecting the artifact, merge the
completed report into `reports/latest-verification.json` with the commands
above and regenerate the derived reports.

For Safety Data linked APIs, refresh operation candidates with:

```bash
python scripts/generate-safetydata-operation-candidates.py --batch reports/data-go-kr/operation-materialization-batches/institution-01.json --limit 10
python scripts/validate-safetydata-operation-candidates.py
python scripts/generate-safetydata-registry-patches.py
python scripts/validate-safetydata-registry-patches.py
```

The `Safety Data operation discovery` workflow runs the same discovery without
credentials and uploads the candidate report as an artifact.

Provider-specific evidence should be accumulated for registered external
adapters:

```bash
datapan catalog verify --registry data/data-go-kr.registry.json --provider q-net --kind external_endpoint --limit 5 --output reports/qnet-verification.json --json
datapan catalog verify summary --input reports/qnet-verification.json --output reports/qnet-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider epost --kind external_endpoint --limit 5 --output reports/epost-verification.json --json
datapan catalog verify summary --input reports/epost-verification.json --output reports/epost-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider ekape --kind external_endpoint --limit 5 --output reports/ekape-verification.json --json
datapan catalog verify summary --input reports/ekape-verification.json --output reports/ekape-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider emuseum --kind external_endpoint --limit 3 --timeout 20s --output reports/emuseum-verification.json --json
datapan catalog verify summary --input reports/emuseum-verification.json --output reports/emuseum-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider forest --kind external_endpoint --limit 4 --output reports/forest-verification.json --json
datapan catalog verify summary --input reports/forest-verification.json --output reports/forest-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider folk --kind external_endpoint --limit 3 --output reports/folk-verification.json --json
datapan catalog verify summary --input reports/folk-verification.json --output reports/folk-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider garak --kind external_endpoint --limit 3 --timeout 20s --output reports/garak-verification.json --json
datapan catalog verify summary --input reports/garak-verification.json --output reports/garak-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider gblib --kind external_endpoint --limit 3 --output reports/gblib-verification.json --json
datapan catalog verify summary --input reports/gblib-verification.json --output reports/gblib-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider airport --kind external_endpoint --limit 6 --output reports/airport-verification.json --json
datapan catalog verify summary --input reports/airport-verification.json --output reports/airport-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider andong --kind external_endpoint --limit 15 --output reports/andong-verification.json --json
datapan catalog verify summary --input reports/andong-verification.json --output reports/andong-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider culture --kind external_endpoint --limit 5 --timeout 20s --output reports/culture-verification.json --json
datapan catalog verify summary --input reports/culture-verification.json --output reports/culture-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider data-gg --kind external_endpoint --limit 18 --timeout 20s --output reports/data-gg-verification.json --json
datapan catalog verify summary --input reports/data-gg-verification.json --output reports/data-gg-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider happysd --kind external_endpoint --limit 5 --timeout 20s --output reports/happysd-verification.json --json
datapan catalog verify summary --input reports/happysd-verification.json --output reports/happysd-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider i815 --kind external_endpoint --limit 5 --timeout 20s --output reports/i815-verification.json --json
datapan catalog verify summary --input reports/i815-verification.json --output reports/i815-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider jeonju --kind external_endpoint --limit 5 --output reports/jeonju-verification.json --json
datapan catalog verify summary --input reports/jeonju-verification.json --output reports/jeonju-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider geoje --kind external_endpoint --limit 6 --output reports/geoje-verification.json --json
datapan catalog verify summary --input reports/geoje-verification.json --output reports/geoje-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider gwanak --kind external_endpoint --limit 3 --timeout 20s --output reports/gwanak-verification.json --json
datapan catalog verify summary --input reports/gwanak-verification.json --output reports/gwanak-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider humetro --kind external_endpoint --limit 8 --output reports/humetro-verification.json --json
datapan catalog verify summary --input reports/humetro-verification.json --output reports/humetro-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider itfind --kind external_endpoint --limit 13 --output reports/itfind-verification.json --json
datapan catalog verify summary --input reports/itfind-verification.json --output reports/itfind-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider korad --kind external_endpoint --limit 15 --output reports/korad-verification.json --json
datapan catalog verify summary --input reports/korad-verification.json --output reports/korad-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider kpx --kind external_endpoint --limit 6 --timeout 20s --output reports/kpx-verification.json --json
datapan catalog verify summary --input reports/kpx-verification.json --output reports/kpx-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider lh-ebid --kind external_endpoint --limit 6 --output reports/lh-ebid-verification.json --json
datapan catalog verify summary --input reports/lh-ebid-verification.json --output reports/lh-ebid-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider mafra --kind external_endpoint --limit 3 --timeout 20s --output reports/mafra-verification.json --json
datapan catalog verify summary --input reports/mafra-verification.json --output reports/mafra-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider myhome --kind external_endpoint --limit 1 --timeout 20s --output reports/myhome-verification.json --json
datapan catalog verify summary --input reports/myhome-verification.json --output reports/myhome-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider naqs --kind external_endpoint --limit 9 --output reports/naqs-verification.json --json
datapan catalog verify summary --input reports/naqs-verification.json --output reports/naqs-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider ncpms --kind external_endpoint --limit 5 --timeout 20s --output reports/ncpms-verification.json --json
datapan catalog verify summary --input reports/ncpms-verification.json --output reports/ncpms-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider nfqs --kind external_endpoint --limit 5 --timeout 20s --output reports/nfqs-verification.json --json
datapan catalog verify summary --input reports/nfqs-verification.json --output reports/nfqs-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider nongsaro --kind external_endpoint --limit 4 --timeout 20s --output reports/nongsaro-verification.json --json
datapan catalog verify summary --input reports/nongsaro-verification.json --output reports/nongsaro-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider oneclick-law --kind external_endpoint --limit 30 --output reports/oneclick-law-verification.json --json
datapan catalog verify summary --input reports/oneclick-law-verification.json --output reports/oneclick-law-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider pqis --kind external_endpoint --limit 4 --timeout 15s --output reports/pqis-verification.json --json
datapan catalog verify summary --input reports/pqis-verification.json --output reports/pqis-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider seoul-bus --kind external_endpoint --limit 5 --output reports/seoul-bus-verification.json --json
datapan catalog verify summary --input reports/seoul-bus-verification.json --output reports/seoul-bus-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider seoul-open-data --kind external_endpoint --limit 5 --timeout 20s --output reports/seoul-open-data-verification.json --json
datapan catalog verify summary --input reports/seoul-open-data-verification.json --output reports/seoul-open-data-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider sisul --kind external_endpoint --limit 20 --timeout 4s --output reports/sisul-verification.json --json
datapan catalog verify summary --input reports/sisul-verification.json --output reports/sisul-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider tour --kind external_endpoint --limit 7 --output reports/tour-external-verification.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider tour --kind service_root --limit 26 --output reports/tour-service-root-verification.json --json
datapan catalog verify merge --input reports/tour-external-verification.json --input reports/tour-service-root-verification.json --output reports/tour-verification.json --json
datapan catalog verify summary --input reports/tour-verification.json --output reports/tour-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider uiryeong --kind external_endpoint --limit 6 --output reports/uiryeong-verification.json --json
datapan catalog verify summary --input reports/uiryeong-verification.json --output reports/uiryeong-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider ulsan --kind external_endpoint --limit 6 --output reports/ulsan-verification.json --json
datapan catalog verify summary --input reports/ulsan-verification.json --output reports/ulsan-verification-summary.json --json
datapan catalog verify --registry data/data-go-kr.registry.json --provider work24 --kind external_endpoint --limit 3 --timeout 20s --output reports/work24-verification.json --json
datapan catalog verify summary --input reports/work24-verification.json --output reports/work24-verification-summary.json --json
datapan catalog verify merge --input reports/qnet-verification.json --input reports/epost-verification.json --input reports/ekape-verification.json --input reports/emuseum-verification.json --input reports/forest-verification.json --input reports/folk-verification.json --input reports/garak-verification.json --input reports/gblib-verification.json --input reports/airport-verification.json --input reports/andong-verification.json --input reports/culture-verification.json --input reports/data-gg-verification.json --input reports/happysd-verification.json --input reports/i815-verification.json --input reports/jeonju-verification.json --input reports/geoje-verification.json --input reports/gwanak-verification.json --input reports/humetro-verification.json --input reports/itfind-verification.json --input reports/korad-verification.json --input reports/kpx-verification.json --input reports/lh-ebid-verification.json --input reports/mafra-verification.json --input reports/myhome-verification.json --input reports/naqs-verification.json --input reports/ncpms-verification.json --input reports/nfqs-verification.json --input reports/nongsaro-verification.json --input reports/oneclick-law-verification.json --input reports/pqis-verification.json --input reports/seoul-bus-verification.json --input reports/seoul-open-data-verification.json --input reports/sisul-verification.json --input reports/tour-verification.json --input reports/uiryeong-verification.json --input reports/ulsan-verification.json --input reports/work24-verification.json --output reports/latest-verification.json --json
datapan catalog verify summary --input reports/latest-verification.json --output reports/latest-verification-summary.json --json
```

The merged report is the release evidence artifact. Provider-specific reports
may stay in `reports/` as supporting evidence, while
`reports/latest-verification.json` and
`reports/latest-verification-summary.json` are included in `manifest.json`.
Skipped and failed results are kept because they explain current provider
boundaries, such as WADL-only metadata, unsupported SOAP operations, separate
key registration requirements, or upstream provider HTML responses.

## Publish

1. Commit generated artifacts.
   Update README Current Snapshot from `reports/coverage.json`,
   `data/provider-index.json`, and `reports/latest-verification-summary.json`
   in the same commit.
2. Tag with `vYYYY.MM.DD`, or `vYYYY.MM.DD.N` for a second release on the same
   date.
3. Push the branch and tag.
4. Create a GitHub Release.
5. Attach the `datapan-registry-snapshot.zip` archive produced by the
   `Draft registry release` workflow, renaming it to the tag-specific release
   asset name if needed, so users can consume the snapshot without relying on
   Git LFS or registry-sized Git blobs.
6. If shard publication is desired, attach the
   `data-go-kr-shards.tar.gz` archive from the same `Draft registry release`
   run after confirming `release-asset-consistency-check.txt` passed.
7. Confirm the `Verify registry release` workflow passes on the tag.

Shard-aware registry artifacts, when generated, must remain additive during the
compatibility period described in
`docs/registry-shard-artifact-strategy.md`. Full release verification continues
to require the canonical registry (materialized from the immutable Hugging Face
revision) until the release verifier, install path,
doctor checks, and downstream consumers explicitly support shard-preferred
fallback behavior.

The `Registry shard validation` workflow is intentionally separate from the
full release gate. It checks shard generator and validator behavior against a
small fixture without Git LFS, credentials, release install, or doctor checks.
It does not prove release readiness. The `Verify registry release` workflow
remains the full release and install gate.

Shard files should not be committed as ordinary Git blobs. The first
publication mode is a compressed GitHub Release asset named
`data-go-kr-shards.tar.gz`, generated from `data/data-go-kr.registry.json` and
validated with `scripts/validate-registry-shards.py`. Keep the archive optional
until downstream consumers support shard-preferred, monolith-fallback
installation and verification.
When the shard archive is attached to a release draft, the release package check
must run with `--shard-archive` so `package-registry-release.py` proves the
archive's `source_registry_sha256` matches the canonical registry artifact in
the selected release manifest.

Do not make a shard archive required for install, doctor, release verification,
or readiness until `datapan-cli` proves fallback behavior for the commands
listed in `docs/registry-shard-artifact-strategy.md`.

## Cadence

Start with date-based releases and keep a weekly scheduled health check running
between releases. The scheduled workflow does not publish a new release by
itself. It proves that the checked-in manifest remains verifiable and that the
latest public release asset remains installable.

Move from scheduled health checks to scheduled release drafting only after:

- the import command is stable across repeated full catalog pulls;
- release verification and readiness reports are consistently useful;
- provider adapter evidence is improving across releases;
- consumers can pin either a git tag or a release asset.

## Non-Goals

- Do not store credentials.
- Do not edit generated JSON artifacts by hand.
- Do not claim every API is callable merely because it appears in the catalog.
- Do not remove failed or skipped verification evidence just to make the release
  look cleaner.

### Keyless DETAIL rotation (Registry V1/V3 diagnostics)

Collector-linked shadow runs keep promotion deltas first (including omission
checks) and use remaining time for diagnostics. Three additional default-branch
rotations are scheduled at 06:07, 11:11 and 23:11 UTC. They use the latest
successfully admitted collector artifact and the manifest-bound canonical
registry; they do not collect another LIST, produce a promotion candidate, or
dispatch promotion. All shadow runs share an Actions concurrency queue.

The cursor is resumed automatically from the most recently completed eligible
same-repository, same-branch shadow workflow that produced a valid, unexpired
`catalogue-detail-rotation-<run>-<attempt>` cursor. Selection uses artifact
creation time and includes earlier attempts of a rerun. History is paginated
across the 30-day retention window; manual dry runs are excluded before artifact
lookups, and reports without cursors do not supersede existing progress. The collector checkpoint
and manual resume remain separate. The rotation has at most one diagnostic
outcome per listed ID per cycle, using actual delta attempts where available.
Promotion retains its own retry policy and can independently recheck a delta.
A new LIST joins the active cycle: added IDs become eligible, omitted IDs are
excluded from the current totals without changing canonical data, and completed
IDs do not restart. A finished cycle waits for a newer observation. Partial or
older observations do not advance it. A mid-item deadline records `incomplete`
if a request started; a deadline before transport dispatch leaves `not_attempted`.
An interrupted in-flight rotation entry carries `incomplete` and an unknown
request count if its outcome was never written.

The DETAIL window is 3,600 seconds. Rotation stops 60 seconds before its end to
reserve time for local output; this does not shorten the promotion delta window.
It also leaves at least 30 minutes of remaining DETAIL freshness for promotion
handoff when the oldest verified update still has that margin. Reported portal slots are an optimistic estimate derived
from time and pacing, not a request-count cap. Reads reuse the existing bounded,
credential-free, no-redirect transport and allowlists, are serial with at most
one request start per second per host, and stop on upstream throttling or the
existing high-failure threshold. Effective throughput depends on requests per
item, latencies, throttling and delta load; the configured cadence is not a
measured cycle duration or proof of V2 compliance.

The diagnostic artifact contains `detail-rotation-cursor.jsonl` (resume state)
and `detail-rotation.json` (`datapan.catalogue-detail-rotation.v1`, reporting
surface). The latter has the admitted observation and cycle identifiers, cycle
start/completion and elapsed seconds, listed/attempted/remaining counts, phase
request/attempt/wall-time counters, and `per_id` with `verified_unchanged`,
`verified_update` (delta evidence, not proof of landing), `unverified` with a
classified reason, `incomplete`, or `not_attempted`. It carries attempt time and
observation so earlier results are not mistaken for checks of today's LIST.
`remaining` counts not attempted; incomplete checks remain separately visible.
Use `unverified_by_reason` for V3 diagnosis without treating unattempted rows as
failures. `verified_unchanged` denotes a keyless DETAIL match, not a successful
authenticated API call, release receipt, or standalone V1 coverage proof. A
stable row's diagnostic never changes rights, candidate rows, promotion findings
or release eligibility. Both rotation modes reuse pinned official Swagger
requiredness only for an exact-scope LIST omission. An explicit conflicting
flag or a changed proof scope remains unverified; a keyless check never supplies
new proof for a requiredness flag.
