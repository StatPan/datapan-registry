# Build a Health live admission envelope offline

The builder reads the Health #141 dedicated first-attempt workflow export:
`runs/<run-id>.json` and exactly the eight mapped `shards/<index>/receipt.json`
files. The caller supplies an already staged, trusted immutable Registry
candidate (manifest, materialized source payload, admission policy, execution
plan and selection policy). The caller must independently establish the
candidate revision and independently verify the Health repository, workflow,
producer commit, run/attempt, and logged aggregate SHA-256 before staging the
artifact. An aggregate cannot authenticate itself; do not derive those pins
from the staged JSON or reuse rehearsal/synthetic outputs. Use read-only,
unchanging input trees under caller-controlled directories. Data #1553 and
Health #141 both pin Registry candidate `dce8f2c73008fea5500e9604a2a6b39db13aa659`.

Run on a POSIX system supporting descriptor-relative opens, `O_DIRECTORY` and
`O_NOFOLLOW`. Provision Python 3.12 and warm the uv dependency cache beforehand;
`UV_OFFLINE=1` prevents uv from fetching anything during the build. Start in the
frozen candidate root so the envelope records the exact relative paths Data
uses: `manifest.json` and `policy/release-receipt-admission.json`.

```sh
cd /absolute/staged-candidate
UV_OFFLINE=1 uv run --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' python \
  /absolute/registry-checkout/scripts/build-health-live-admission.py \
  --candidate-root . \
  --candidate-revision "$CANDIDATE_COMMIT" \
  --health-root /absolute/staged-health-artifact \
  --producer-revision "$HEALTH_COMMIT" \
  --run-id "$HEALTH_RUN_ID" \
  --aggregate-sha256 "$HEALTH_EXPORT_SHA256" \
  --admission-time "$ADMISSION_TIME"
```

`HEALTH_RUN_ID` is `health-run-gha-<numeric-run-id>-1`. A successful call prints
one envelope to stdout; a rejected call prints only a failure diagnostic to
stderr. The builder verifies that each plan member matches the selection policy
in shard order (dataset ID, operation name and operation ID), with the same
typed execution bounds and safe parameters. It binds the raw aggregate and
the static candidate plan, checks every mapped shard's exact bytes and
verified/redacted state, and uses
the producer completion timestamp rather than re-dating older evidence. The
completion and each of the eight observations must be within 600 seconds of
the explicit admission time and cannot be in the future. The producer declares
source revision and raw candidate digests in the aggregate; the individual
shard files only declare index, terminal state and redaction. Their binding to
the run, plan membership, and Registry policy comes from the aggregate's
per-index byte digests and mappings, not from invented shard fields.

This tool does not admit or publish a release, download artifacts, or invoke
any producer. For later validation, use the same relative `--manifest` and
`--policy` paths recorded in both envelopes and pass the original Health root.
Pre-publication admission still requires the independent Data receipt and its
bound artifacts, full candidate verification and a caller-owned admission
clock. No live producer run is implied by a passing offline test.
