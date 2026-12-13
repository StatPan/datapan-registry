# Official data.go.kr request requiredness

`49090621613.json` is the digest-pinned provenance companion to the `required`
booleans on canonical `request_params`. For each flag, join the catalogue
`id`, `source.raw.operation_seq`, and the exact parameter name to the sidecar;
`operation_id` is the standard Registry operation-manifest identity. The
`captures` entry for that dataset contains the official page URL, full original
HTML SHA-256, retrieval time, and UTF-8 byte range of the inline Swagger JSON
(half-open, before HTML unescaping). The operation and parameter JSON pointers
are relative to that extracted Swagger 2.0 document. A `query` location here
is source evidence, not a new field in the canonical Registry schema.

One exact GET and one case-sensitive, unambiguous query declaration must
support the literal boolean. OpenAPI `produces` media types share the same
request declaration on one operation; separate JSON/XML routes and ambiguous
or conflicting declarations do not supply flags. No request examples,
credential values, response bodies, extra catalogue facts, approvals, or rights
are added. Missing evidence is not an optional declaration. The raw captured
HTML is not checked into this public repository.

The evidence inputs are the #970 historical audit ledger and per-operation
JSONL from PR #984 (`9cc36f589a8867f4d3d696611a3b37e8e04e00a6`); this is not
an execution result. `build-official-request-requiredness-proof.py` replays
against the historical Registry payload and flat capture receipts represented
by that ledger, with local raw pages under `requiredness-downloads/<id>/page.html`
or `official-<id>/page.html`. Run it with isolated Python (`-I`, with the
trusted script directory explicitly inserted into `sys.path`), passing
`--registry`, `--manifest`, `--audit`, `--operations`, `--capture-root`, and `--output`.
The builder verifies input digests, rights selectors, original page bytes,
exact operation and parameter selectors independently of the audit JSONL, and
checks all projected flags against the reviewed JSONL. It never fetches.

Use `scripts/materialize-official-request-requiredness.py --check` to validate
the canonical binding. The explicit `--write` mode only fills absent flags
under unchanged, proved scope; it refuses conflicts. `make verify-fast`
checks the binding without rewriting it. Shadow reconciliation never treats a
missing, independently proved `required` field as a fresh operation change,
but it does not suppress explicit contradictions or drop bound flags when a
route, parameter, or rights scope changes. Such changes require review.

`required: false` records what Swagger declares; it is not proof of safe
omission. `conditional_requirement_hint` points to explicitly detected joint
or conditional rules without copying descriptions or request values. In
particular, `15156866:65762` requires both coordinates in coordinate-search
mode, although both Swagger flags are false. Such operations never appear in
`offline_omission_candidate_operation_ids`. The latter is a shortlist for the
historical missing-parameter cohort only, not an execution authorization or a
claim about parameters outside that cohort. It does not change runtime
eligibility or approval.
