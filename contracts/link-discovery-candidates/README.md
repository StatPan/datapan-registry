# LINK discovery candidates

This directory is not an input to the executable provider-operation declarations,
canonical registry, release manifest, runtime, or rights pipeline. The 26 entries
are discovery observations, not API operations, route aliases, rights
assessments, or promotion decisions. `verified_at` is when the shadow producer
recorded the detail, not a claim that the URL still resolves or is safe to call.
The validator does not open any URL.

## Snapshot replay

From the registry root with the local Git LFS registry already materialized:

```sh
UV_OFFLINE=1 uv run --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' \
  python -I scripts/validate-link-discovery-candidates.py \
  --shadow-dir /absolute/path/to/catalogue-shadow-49046462731-1 \
  --collector-archive /absolute/path/to/original-collector.zip
```

Both inputs are required: the locally retained `evidence.json`,
`candidate.registry.json`, and `details/<sha256>.json` from shadow run
**49046462731**, attempt **1**; and the original ZIP for collector run
**49046097475**, attempt **1**, artifact **16647506188**. Do not publish either
raw artifact. Replay checks the collector ZIP digest before opening it and checks
its `candidate.registry.json` and `upstream-refresh-evidence.json` against the
shadow observation's pinned digests. It also checks the shadow evidence and
registry digests and binds each dataset ID, observation time, and exact public
discovery URL to a content-addressed LINK detail. The catalogue, page, and
resolver digests are commitments from that detail; the upstream response bodies
aren't replayed. The historical baseline digest is producer metadata, not a
replay of that registry. This is local content verification, not independent run
attestation.

All 26 organizations and organization codes come from the collector row's
`source.raw.org_nm` and `source.raw.org_cd`, bound to the exact dataset by
`source.raw.list_id` and `source.raw.api_type == "LINK"`. Eleven subjects also
have a matching LINK row with an empty operation list in the shadow registry.
The other fifteen were held additions: their collector rows establish source
identity and organization, but they are absent from the shadow registry, not
shadow rows with empty operations. No upstream rights metadata or raw query
material is copied; the published URLs contain only the reviewed public
navigation fields.

The replay checks collisions among candidates, in the pinned shadow registry,
and in the current source registry. Candidate identity compares the original
resolver URL exactly. Collision detection is deliberately more conservative
(e.g. HTTP/S scheme, query ordering, empty parameters and a trailing slash do
not distinguish candidates); it creates no aliases. A same-subject guide URL is
not an operation. In particular, both Gwangjin board URLs remain separate:
15063655 (B01) and 15063658 (B02). The five overlapping subjects and the subject
with an existing operation (15139450) remain explicitly excluded.
