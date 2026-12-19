# Derived request values v1 (offline, additive)

This pilot produces a candidate for the exact reviewed set of **all required,
non-auth** query parameters of one operation, or no values. A complete result is
`binding_kind: derived`, not a copied example, not permission to execute, and
not V1 credit. This contract does not read or write canonical defaults,
publication schemas, plans, allowlists, activation state, runtime/API, or
immutable historical proofs. No production evidence or policy is bundled.

## Independent trust inputs

Call `evaluate` (or `evaluate_for_rotation`) with five keyword arguments:

- `scope`: trusted tuple `(identity_key, official_api_id, official_api_version,
  operation_id, parameter_contract_sha256)`. The last two members are lowercase
  SHA-256 values. The caller independently matches the exact Registry operation,
  endpoint, upstream API/version, and current canonical parameter contract. The
  tuple is neither discovered from the candidate nor upgraded by a new capture.
- `authorities`: pass the independently reviewed frozenset of
  approved IDs. Membership alone grants nothing; the separate `refs` pins each
  permitted authority to a role, exact parameter, source and review record.
- `refs`: a trusted tuple of `EvidenceRef(role, parameter, authority, sha256,
  pointer, source_url, source_sha256, source_pointer)` grants for that scope.
  A reviewer must authenticate the official capture and verify that each
  assertion faithfully describes its cited original span, without omitting
  conflicts, caveats, additional mandatory fields or applicability constraints.
  No URL suffix, SHA supplied by the candidate, or `official: true` claim
  establishes this trust. This module does not implement reviewer identity,
  fetch/receipt verification, normalization of official prose, or signing.
- `blobs`: an untrusted digest-to-local-bytes mapping carrying both original
  source captures and separately pinned normalized review JSON. Actual bytes
  are SHA-256 checked and exact selectors replayed on both. JSON pointers are
  plain RFC 6901, not URL fragments; source-only selectors can also use
  `bytes:<start>:<end>` (zero-based, end-exclusive). The source selector must
  resolve to versioned issuer facts or a native document with a supported
  deterministic extractor. Registry review metadata is not required upstream.
  For `query`, the pin is the original #998 portal HTML and exact inline
  Swagger byte range, with separate normalized operation/parameter pointers;
  the #998 extractor independently revalidates source dataset, rights, HTTPS
  operation identity, exact unique query declarations, required bools,
  sibling aliases, mirror conflicts and conditional hints. For reviewed date
  slots and every exact required `cond[NAME::EQ]`, explicit conflicting
  operator language in the raw declaration or corroborating portal mirror
  rejects even a complete independent review, regardless of reviewed kind.
  A malformed raw or mirrored description rejects rather than being treated
  as absent. Symbols and contextual range wording are recognized without
  treating status labels like `이상 여부` as numeric comparisons.
  For a supported
  Swagger paging or format rule the same raw pin adds `#/...` to select the
  actual declaration; minimum, maximum or enum must match the review.
  Independently pinned rules cannot bypass raw declaration constraints: each
  selected wire value must also satisfy the exact declaration's scalar type,
  enum, bounds and supported length/format limits. Unsupported constraints
  (such as patterns), malformed constraints and mismatches reject rather
  than being dropped. Defaults and examples are never value sources.
  The remaining semantic roles require structured issuer facts matching the
  reviewed fields (not capture/authority metadata or the canonical digest
  preimage). No unsupported prose or unrelated span qualifies by pinning.
- `evaluation_time`: explicit UTC second `YYYY-MM-DDTHH:MM:SSZ`, never host time.
  A record must have been captured by that instant, remain within its reviewed
  half-open validity window, and be at most 30 days old (inclusive). Date
  conversion uses local IANA zoneinfo; record the tzdata release used for any
  cross-environment replay involving a timezone other than `UTC`.

Every resolved review record is a JSON object with common fields `role`,
`scope` (the five entries as an array), `parameter` (exact case-sensitive wire
name or null for operation/joint), `authority`, `captured_at`, `valid_from`,
and `valid_until`. Other fields are whitelisted by role below. A pointer or
capture from one operation, revision, parameter, authority, or evidence role
cannot be replayed for another. Keep refs and captures credential-free; pins,
public source URLs and selectors can appear in a successful offline proof,
whereas blockers expose only fixed status/reason codes. Duplicate assertions,
unknown fields, extra pins, duplicate JSON members, and non-current reviews
are rejected. This conservative v1 rejects data it cannot represent; never
coerce or silently drop evidence to fit it.

## Allowed assertions and derivations

| Role | Additional record fields and proof obligation |
| --- | --- |
| `operation` | `parameters` maps exact required non-auth query names to allowed kinds; `method` must be `GET`, `endpoint` plain HTTPS with no query/credentials, `gate` must be `unconditional_exact_query`, `access` must be `public_free_unrestricted`, `effect` must be `reviewed_bounded_read_only`. The full `canonical_parameters` preimage of `parameter_contract_sha256` (the existing `operation_manifest_requirements` and `registry_parameters` objects) is independently pinned and rehashed. Registry and manifest must agree on every exact name and explicit requiredness; when original rows omit `location`, a matching `query` source is mandatory. Auth designation comes from the exact manifest `auth_parameter_names`, not an implicit `auth: false`; conflicts in explicit fields reject. Canonical type and enum must be consistent with each chosen value, and case/underscore aliases are rejected across required, optional and auth rows; `parameters` must exactly cover mandatory non-auth slots. `default_params` must match the canonical preimage and be absent (`null`) or empty (`{}`); `conditional_parameters` and `aliases` must be empty, and `smoke` must be null. The separately authenticated source assertion and reviewed operation record must agree on all facts, including transport, rights, applicability, absence of overrides and side effects. GET alone does not prove safety. |
| `query` | `operation_name`, `operation_pointer`, `parameters` (the exact #998 facts, including their `required`, `location` and pointers), and `capture` (original `sha256`, `url`, `retrieved_at`, `swagger_byte_range`, `rights_selector`). Binds the full query set from the pinned raw document; never substitutes for a value or bounded-effect review. |
| `rule` (`page`, `page_size`) | `kind`, `minima` (exactly one documented integer), `maximum` (reviewed integer ceiling consistent with the minimum). Use only that minimum, page `1` or page size `1..10`; never substitute a smaller value or use an example. |
| `rule` (`format`) | `kind`, `enum` (single documented applicable literal `json` or `xml`). Multiple members do not authorize a preference or fallback. |
| `rule` (`code`), `table`, `row` | `rule` has `kind`, `table`, and exactly one officially named applicable `member`, not “any” member. `table` has `table` and `rows`; its `row` pin must resolve directly to a row inside the same pinned table, same authority, operation and slot. The source table JSON pin likewise selects an array and the source row selects a direct child whose `table`, `member`, `value`, `valid_from`, and `valid_until` agree with the review. Duplicate matching members reject even if values agree. Only bounded public decimal classification codes of 1–7 digits are represented; preserve leading zeroes. No personal, station, agency, account, arbitrary record or secret identifier earns admission on syntax alone. |
| `rule` (`date`), `operator` | `rule` has `kind`, `format` (`YYYYMMDD` or `YYYY-MM-DD`), `timezone`, and nonempty `windows` listing every applicable inclusive `[YYYY-MM-DD, YYYY-MM-DD]` bound. A separately pinned `operator` document (a different SHA and URL, not a second selector into the date rule’s document) must explicitly agree with the reviewed `operators: ["EQ"]`, `meaning: "exact_completed_local_calendar_day"`, and identical `timezone`. Choose the latest day of the intersection at or before the previous local calendar day. Invalid calendars, unproven or contradictory cutoffs, invalid timezone, incomplete bounds, non-completed days and empty intersections reject or remain missing. Never infer dates from format or infer as-of semantics from a name. |
| `joint` | `parameters` lists exactly the same required names. `mode: "independent"` explicitly attests there are no additional cross-field constraints; `mode: "fixed"` requires `values` equal to the entire individually derived wire map. Date+code additionally requires each selected local day to be fully covered by the code's official applicability interval, not just a currently valid code. A mismatch does not trigger backtracking or a different member/day. |

Only literal `cond[NAME::EQ]` query syntax is supported (for dates and codes),
not `LIKE`, conditional requirements, or aliases. An exact field's spelling
is preserved down to the CLI wire. Empty required sets and unsupported kinds
such as free text are outside this contract. Each complete result contains the
review and source pins for *every* field and the joint proof. Missing or
rejected results contain no partial values or source details; for an offline
cohort, retain the independently trusted refs with its operation identity and
count `missing_evidence`, `rejected`, and `derived_complete` separately.
Blockers report the first stop reason, not an exhaustive diagnosis; date rules
are evaluated before non-date rules in a mixed operation.

## Wire and reproducibility

`evaluate_for_rotation` returns `(proof_or_blocker, operation_or_none)` without
creating a plan. Only a complete proof produces the exact CLI operation shape:
`op_id`, `binding_kind`, `default_params` (`map[string]string`), `evidence_refs`
(sorted unique SHA-256 strings including the proof and all reviewed/source
blob digests). The issuer-side proof includes contract version, full scope,
explicit evaluation time, native params, and detailed evidence refs. A live
consumer cannot use the presence of these fields as authentication. Registry
[#1007](https://github.com/StatPan/datapan-registry/issues/1007) wires verified
bindings into rotation inputs; CLI
[#233](https://github.com/StatPan/datapan-cli/issues/233) consumes an independently
authenticated plan and proves actual use. Neither is activated here; **V1 +0**.

Use UTF-8 JSON, recursively sorted keys, compact separators, no BOM, no HTML
escaping, and no non-finite numbers. Add one final LF **only** to Registry
`proof_bytes`; include that LF in its SHA-256. The compact CLI operation and
used-params map digests have **no** final LF. The synthetic date+code test
asserts these SHA-256 vectors (not actual bindings):

| Object | Digest |
| --- | --- |
| Registry proof, with LF | `e565b1e4209a0571fc97523c4cfe3ed7dc3d607a56ce55a963f75429387c998b` |
| CLI operation, compact, no LF | `ca37b53c426d5efaef2e53b3bfe97e84ec3d0069e419bdc07b648b66de0ff65e` |
| CLI `default_params` map only, compact, no LF | `388f2b5b366d258618c76661a7bbcefa093c4c800b95264f525414f146edc81f` |

## Frozen #998 cohort replay (#1006)

The actual frozen `dc64d121` preimages and all matching original source bytes
were replayed offline. The 123 date/admin pairs are included in the 435 #998
operations; they are not an additional denominator. Acceptance here means a
complete derived binding, not successful execution.

| Scope replay | Binding disposition | Reason | Operations |
| --- | --- | --- | ---: |
| Verified | Not admitted | Actual source contradicts `cond[BASE_DATE::EQ]` with `미만` (strictly less than) | 123 |
| Verified | Not admitted | Conditional query requirement | 1 |
| Verified | Not admitted | No required non-auth parameters | 30 |
| Verified | Not admitted | No separately reviewed bounded-operation and complete value evidence | 281 |
| Verified | Accepted | Complete derived binding | 0 |

No operation failed because canonical `location` or `auth` was absent. For the
pair cohort the real raw date declaration conflicts with its exact query key;
a synthetic regression separately confirms that resolving that conflict still
requires proven date windows and an applicable official code-table row. The
three native-preimage regression fixtures are `15154966:64641`,
`15154966:64640`, and `15157485:68005`; the tests load their actual bytes from
hash-pinned snapshots rather than inventing extra fields. The read-only cohort
harness runs the same canonical and source validators, and first exercises the complete
  evaluator on the real `15154966:64641` capture with synthetic reviewed inputs
  that must not produce a projection even if the date field is marked `code`.
  The cohort run does not mint an
operation-safety review or derive an input from #998 requiredness alone.

Reproduce the per-operation TSV on the exact frozen catalogue, manifest and
#998 sidecar, with the independently captured original HTML files available at
`<capture-root>/requiredness-downloads/<id>/page.html` or
`<capture-root>/official-<id>/page.html`. No raw sources are added to this
repository. The input prior census SHA-256 is
`77e8c4471c5e94aebf31112742cbabc2cdee1dc86894ec970116e4751512451a`;
the complete 435-row output SHA-256 is
`863a47ec266e24903c80bd7eded42a4d6985444629da35969876cf23b8431765`.
Keep the output outside the worktree; the harness refuses to overwrite it.

```sh
uv run --offline --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' \
  python -I -B "${PWD}/tests/test_operation_derived_request_values.py" \
  --replay-cohort /absolute/capture-root /absolute/required-class-dispositions.tsv /absolute/new-output.tsv
```

From the repository root, run the new synthetic and old safe-value tests:

```sh
uv run --offline --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' \
  python -I -B "${PWD}/tests/test_operation_derived_request_values.py"
uv run --offline --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' \
  python -I -B "${PWD}/tests/test_operation_safe_request_values.py"
```
