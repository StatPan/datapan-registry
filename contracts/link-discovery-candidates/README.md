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
  python -I scripts/validate-link-discovery-candidates.py --shadow-dir /absolute/path/to/catalogue-shadow-49046462731-1
```

Use the locally retained `evidence.json`, `candidate.registry.json`, and
`details/<sha256>.json` from shadow run **49046462731**, attempt **1**. Do not
publish the raw artifact. The contract pins the evidence and registry bytes,
checks the producer's collector admission metadata, and binds each dataset ID,
observation time and exact public discovery URL to a content-addressed LINK
detail. The catalogue, page and dataset-bound resolver digests are commitments
from that detail; the response bodies aren't in this input and are not replayed.
The historical baseline digest is also producer metadata, not a replay of that
registry. This is local content verification, not independent run attestation.

Eleven subjects have a LINK row with an empty operation list and an organization
in the shadow registry. The other fifteen were held additions, not present in
the shadow registry and therefore contributing no registry operations. Neither
the supplied evidence nor the detail records name their organizations; these
entries explicitly say `organization: null`. Their source IDs and catalogue
URLs are bound to the dataset-specific producer evidence, not attributed from
host names. No upstream rights metadata or raw query material is copied; the
published URLs contain only the reviewed public navigation fields.

The replay checks collisions among candidates, in the pinned shadow registry,
and in the current source registry. Candidate identity compares the original
resolver URL exactly. Collision detection is deliberately more conservative
(e.g. HTTP/S scheme, query ordering, empty parameters and a trailing slash do
not distinguish candidates); it creates no aliases. A same-subject guide URL is
not an operation. In particular, both Gwangjin board URLs remain separate:
15063655 (B01) and 15063658 (B02). The five overlapping subjects and the subject
with an existing operation (15139450) remain explicitly excluded.
