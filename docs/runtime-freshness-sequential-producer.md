# Staged sequential runtime freshness producer

This change does **not** update `.github/workflows/runtime-freshness-verify.yml`,
activate the supervisor, change schedules, or repin the CLI. The supervisor
has no executable producer entry point or default CLI adapter; direct invocation
fails closed. Its current evidence is offline, mock-only. Do not run the old CLI
through this path or treat a checkout, draft PR, or version string as approval.
The #969 selector and #971 receipt-compatibility tests remain separate.

## Activation follow-up

1. Wait for **datapan-cli v0.1.45 to be released and explicitly confirmed**.
   Review the release SHA and the shipped wire relative to datapan-cli #224.
   Implement and test the release-bound `Verifier` adapter from authentic,
   offline fixtures. Confirm the per-host request count, applied request
   spacing (at least one second), stop reason (HTTP 429 / `rate_limited` /
   data.go.kr provider code `22`), and how `Retry-After` presence is reported.
   The adapter must distinguish absence from zero requests, validate metadata
   and bind it to that CLI invocation, preserve the catalog report/exit
   semantics, and reject missing, ambiguous, contradictory or malformed data.
   Confirm the actual trusted invocation contract; no inferred flag or legacy
   fallback. If the released wire cannot establish these properties, leave
   the producer inactive. Update CLI checkout refs only in the reviewed
   activation follow-up, following the [external checkout policy](external-cli-checkout-policy.md).
2. Use **one credentialed producer job** with one supervisor for shard indices
   `0..7`, CLI merge, and Registry receipting. No matrix, second producer job,
   or separate consolidation job. Give the producer the **same repository-wide
   constant Actions concurrency group** across schedule and manual dispatch;
   do not key it by event, branch, shard, or run ID. Use
   `cancel-in-progress: false` so newer runs never interrupt an active producer.
   Put this group on the producer job, not the entire workflow: the independent
   scheduled catalogue-observation watchdog keeps its existing behavior and
   permissions and does not share the producer lock.
3. Set the producer job timeout to at most **60 minutes**, including setup,
   cleanup and upload. Take a monotonic start timestamp before setup (same
   runner/clock), reserve a five-minute margin outside the supervisor and pass
   the original start to the supervisor. It uses the earlier of that original
   start + 3600 seconds and supervisor start + 3300 seconds, reserves process
   cleanup time, and caps each plan (120 s), verify (600 s), merge (120 s) and
   receipt (120 s) step against the remaining shared deadline. Budget setup and
   upload together within the margin; the workflow timeout is the outer cap.
   Only verify inherits a caller-supplied credential environment. No command
   uses a shell or logs raw output, command arguments, evidence values or keys.
   The released adapter's local parsing must also be bounded, with no requests
   except those in its supervised CLI subprocess.
4. Do not queue or retry a later shard after HTTP 429, provider code `22`, a
   rate-limited stop, or any `Retry-After` indication. Do not sleep that header
   out and resume. Prove the released CLI stops further requests to the
   throttled host on the first 429 or code `22`, with no in-shard retry of
   that request. Once the CLI exits, the supervisor checks its evidence before
   any further subprocess. The supervisor independently rejects quota or
   throttle codes `22`, `23` and `429` observed in either raw report provider
   code field, even if adapter metadata says there was no stop. The CLI must
   not detach processes from its group.
   A successful observation allows the next CLI verification only after at
   least one monotonic second from the prior CLI completion/group cleanup.
   The supervisor compares each shard's declared registry and manifest hashes
   (including any operation bindings) against the local trusted input bytes.
   Use an owned same-filesystem staging parent on Linux for atomic no-replace
   publication. Failure, cancellation, overlap, or timeout never admits a
   partial run; upload still requires successful supervisor completion.
5. Keep the rotator inputs and the exact eight `batch-plan.json`,
   `verification.json`, `exit-code.txt` triples. Run existing `catalog verify
   merge` once with eight explicit `--input` paths in shard order, and the
   existing receipt builder with `--expected-shards 8` and the same run ID.
   Preserve the existing consolidated artifact name and its two-file layout
   (`verification.json` and `run-receipt.json`) for the import workflow. Upload
   only after full supervisor success; if retaining shard artifacts, use the
   existing shard names with only the admitted triples. Never upload the
   scratch directory, raw CLI traces, CLI stdout/stderr, request URLs, params,
   response values or credentials. The adapter must provide secret-free report
   files and retain only verified safe report fields, not free-text wire data.
   The supervisor rejects raw request fields and verifies exact coverage,
   complete status counts and unchanged merged rows before receipting.
6. Update and test the existing workflow invariant checker in the activation
   follow-up (it currently asserts the unchanged matrix). Prove checkout and
   receipt compatibility, concurrency, timeout, credential isolation and
   fail-closed upload with offline tests before proposing activation.
