# Datapan Unified API Spec (`datapan.api-spec.v1`)

`datapan.api-spec.v1` is the canonical, multi-provider API specification IR for Datapan. Instead of maintaining incompatible upstream JSON dumps per portal (`data.go.kr`, `open.assembly.go.kr`, `law.go.kr`), all factual endpoint, parameter, response field, dialect, and source-rights metadata is compiled into one schema ([`schemas/datapan.api-spec.v1.schema.json`](../schemas/datapan.api-spec.v1.schema.json)) and distributed as small per-provider sharded archives.

## Architecture

1. **Declarative Dialect (`dialect`)**:
   - `auth`: `{kind, param_name, location}` (`KEY`, `OC`, `serviceKey`, etc.)
   - `pagination`: `{kind, page_param, size_param, default_size, max_size}` (`pIndex`/`pSize`, `page`/`display`, `pageNo`/`numOfRows`)
   - `response`: `{formats, default_format, format_param, envelope_kind}` (`assembly_head_row`, `law_root_key`, `data_go_kr_body`, etc.)
   - Generic SDKs, `datapan-cli`, `datapan-health` probes, and Web playgrounds drive all requests purely from `dialect` + operation metadata without provider-specific branching.

2. **Fail-Closed Zone A / Zone B Rights (`distribution_policy`, `rights`)**:
   - Upstream licenses default to `byo_local_only` (Zone A BYO execution only) unless verified `commercial_ok=True`, `third_party_rights=False`, and non-restricted license code (`hosted_pack_ok`, Zone B).

3. **Checked-In Specs & Sharded Release Archives**:
   - Compact checked-in specs live in `specs/v1/` (`open_assembly.spec.json`, `law_go_kr.spec.json`).
   - Full `data_go_kr` specs are compiled deterministically at release time from `reports/data-go-kr/operation-manifest.json` + `data/data-go-kr.registry.json` without inflating git history.
   - `scripts/build-unified-api-specs.py --archive-dir <dir>` emits byte-identical per-source archives (`<source_id>.spec.tar.gz`) plus `index.json` ([`schemas/datapan.api-spec-index.v1.schema.json`](../schemas/datapan.api-spec-index.v1.schema.json)) staged under `release/api-specs/` in `.github/workflows/huggingface-distribution.yml`.

## Local Validation & Build

```bash
python scripts/build-unified-api-specs.py --validate
python scripts/build-unified-api-specs.py --archive-dir /tmp/api-specs
python scripts/build-unified-api-specs.py --check-archives /tmp/api-specs
python -m unittest tests/test_unified_api_specs.py
```
