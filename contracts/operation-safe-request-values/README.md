# Operation safe request values (offline)

This contract records **published values for exact required query parameters**. It is not a runnable request recipe, a rights decision for hosting/redistribution, or a declaration that a verification call will succeed. It is supplemental to the catalogue list and does not change list rows, runtime plans, import receipts, or the CLI pin.

## Admission and evidence

- The only admitted source form in this pilot is a reviewed local copy of a public data.go.kr detail page with inline Swagger 2. The review pins source bytes, dataset + upstream operation identity, registry operation ID, official Swagger operation ID, exact HTTPS endpoint, and read-only retrieval purpose. The tool does not download anything or follow references. The catalogue and operation manifest are pinned separately, and their snapshot link and exact parameter contract are validated.
- JSON-LD on the same page must explicitly bind the dataset and declare unrestricted use and free access. Conflicting explicit catalogue rights, paid/approval-bound or deleted catalogue rows, ambiguous transport/parameters, mutation-capable paths, missing rights/review, or digest mismatch are not admitted. `GET` by itself is not read-only review authority.
- Only explicitly required, single query pagination controls are in scope. The source must declare a scalar example/default or a narrowly matched pagination description on the official operation or its catalogue request label. The numeric value must fit the declaration and the local first-page budget (page `1`, page size `1..10`). Never choose an enum member, synthesize a smaller number, copy a record identifier or key, or assume a date, code, filter, free-text input, or URL. Unsupported declaration forms remain unknown.
- For each retained value, the evidence carries its exact selector, the official required-parameter declaration pointer, source hashes, and inline JSON byte ranges (zero-based, end-exclusive). Unknown required names are documented separately from the retained values. Nothing is exported to `default_params`.

## Pinned historical assessment

The denominator is the **553 operations / 258 dataset IDs** whose reason was `missing_required_params` in `reports/runtime-freshness-imports/49090621613.json` at `a22ff041`. The run's producer revision `d891a75a` has the same registry and operation manifest blobs. The assessment preserves historical result/binding hashes as references, not as a claim that a changed request would match those hashes. The import records the skip reason; it does not supply the V3 `missing_params` names. A V3 runtime list, if later admitted for that exact run/operation, is a separate runtime diagnostic. Neither catalogue request names nor Swagger-required names reconstruct it.

For value extraction, two exact source cases were assessed after two serial keyless reads of `/data/<id>/openapi.do` (`200`, no retries or redirects). No provider API was executed:

- `15156054:65240`: Swagger lists `pageNo=1` and `numOfRows=10` as published pagination defaults in the parameter descriptions. Other required inputs remain unresolved under this policy. The pinned CLI already supplies pagination, so these two facts cannot remove the historical skip. The output is partial evidence, **not** an instruction to override the CLI's existing one-row request.
- `15157485:68005`: Swagger requires pagination but does not publish values for it and the catalogue labels do not supply them either. Zero values admitted. We did not guess what caused this operation's historical skip.

Confirmed skip transitions: **0**. **551 operations were not assessed**. This is not a claim that no other operation can transition.

The CLI reads `operation.default_params`; the existing generator's `parameter_contract_sha256` includes canonical `default_params`. Injecting new values only into the temporary batch registry would leave the plan binding tied to a different request. Changing the canonical contract instead would require a separate revision and new bindings—not a reinterpretation of the old rows. The generator and #969 selector are intentionally untouched.

## Replay

The reviewed raw pages are not checked in. Reuse the exact captured bytes; a fresh download with a different digest is a new observation and cannot be substituted silently. From the repository root, pass their absolute local paths. `-I` isolates processing of downloaded input; only the repository's own `scripts` path is added back explicitly.
Historical catalogue, operation manifest, import and any persisted fallback are read from Git revision `a22ff041959deeee4a72353d0118e3394a7552f7`, never the current checkout. The Registry payload must already be available in the local Git LFS cache at the OID in that revision; exact size and SHA-256 are verified and a missing object fails closed without a fetch.

```sh
PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' \
  python -I -c 'import pathlib,sys; sys.path.insert(0,str(pathlib.Path("scripts").resolve())); from operation_safe_request_values import main; raise SystemExit(main())' \
  --capture data_go_kr:15156054:65240 /absolute/path/to/15156054/page.html \
  --capture data_go_kr:15157485:68005 /absolute/path/to/15157485/page.html
```

## Cohort triage and requiredness

`operation_safe_request_inventory.py` applies the pinned CLI name heuristic to all 553 exact catalogue operations. It reads each param name and label and emits counts; pass `--include-projected-names` to obtain classified names and pointers to the original descriptions. The catalogue request objects in this cohort have no explicit parameter types or requiredness. Overlapping class counts and exclusive-class counts are diagnostic upper bounds, not projected wins. Never use a format hint like `YYYYMM` to synthesize a timestamp: a date/period anchor needs an exact operation-specific admissible range and a bounded query shape, in addition to its declared format. A region code would need a required query slot, exact operation binding to the named code system, provenance for the code-table row, and an authorized bounded operation. Agency/station IDs, personal identifiers, and free text remain outside the value pilot.

`operation_safe_request_requiredness.py` compares those *projected* missing names to exact official Swagger flags, segregated by source rights. An absent name, missing explicit flag, incomplete source identity, or parameter-contract mismatch yields unknown, not optional. `all_optional` means that dropping the heuristic alone would remove that **parameter gate** if the contract consumes the official flags; it is not an authorization or assurance of attemptability in production. Do not insert artificial defaults to work around wrong requiredness. The diagnosis belongs in the CLI at producer pin `d4226321`: `internal/datago/verification.go:222–243` (`VerificationParams`), especially `:238–242`, and `:416–425` (`isProbablyOptionalParam`). Registry's `scripts/generate-runtime-freshness-batch.py:58–83` copies rather than classifies operation parameters. A future requiredness projection must preserve unknown states and change the signed/digested operation contract before a new run uses it.

For requiredness replay, use a captured-doc directory with one `<dataset_id>/page.html` per additional source, alongside a TSV receipt with `dataset_id`, HTTP status, UTC retrieval time and SHA-256 for each `200`. Prior captures pinned by `requiredness-initial-captures.json` are read from neighboring `official-<dataset_id>/page.html` folders. Pass `--capture-root` and `--capture-receipts` to `operation_safe_request_requiredness.main` under the isolated command pattern above. `--include-per-operation` adds evidence pointers and separate per-operation outcomes. No command performs network I/O.

All 258 cohort-detail pages returned HTTP `200` in the serial keyless run (including six initial captures). No redirects, retries, throttles or provider operations. The replay has these row counts:

| Source rights signal | All projected missing names optional | Mixed | All required | Unknown |
| --- | ---: | ---: | ---: | ---: |
| Unrestricted and free in bound source | 203 | 172 | 60 | 10 |
| Explicitly restricted — excluded | 3 | 8 | 97 | 0 |
| Unverified | 0 | 0 | 0 | 0 |

The unknown rows are eight missing/ambiguous exact GET declarations, one official label mismatch, and one parameter-name conflict. The 203 are candidate parameter-gate corrections, not observations of successful requests. The seven `stdgCd` cohort rows binding to official administrative code examples all declare that parameter optional; a new required default would mask the defect. Dataset `15157347` (33 cohort operations) declares KOGL-2 and third-party restrictions; its date-format declarations do not establish a bounded admissible anchor. These targeted checks did not promote date or region values. `requiredness-49090621613.json` records source digests, retrieval times, and source byte ranges; `requiredness-operations-49090621613.jsonl` carries all 553 outcomes, exact pointers for documented flags, and the corresponding historical Registry parameter hash. Keep raw captures outside the repository.
