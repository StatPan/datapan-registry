# Catalogue absence snapshots

This immutable, dated observation records canonical IDs not found in one collector list. It is negative evidence only, not deletion, a canonical tombstone, or an authoritative determination. List completeness is unknown. The 322 IDs are excluded only from this observation's current-list V1 denominator and V3; they remain canonical. If an ID reappears it returns to evaluation. No collector payload or URLs are distributed here.

The snapshot binds collector archive and member digests, canonical revision and source digest, shadow run and evidence digest, observation time and identity. It does not claim that the shadow's prior canonical key equals the source revision; the shadow candidate digest is the source digest. Keep all original inputs to independently replay this observation; the snapshot alone cannot establish their contents.

Offline replay (supply original local files; no network):

```sh
uv run --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' python -I scripts/validate-catalogue-absence-snapshot.py contracts/catalogue-absence-snapshots/2026-12-13.json data/data-go-kr.registry.json /path/to/list.zip /path/to/evidence.json
```

The source file must have the pinned digest, including when replayed from a later checkout. A different observation requires a new independently designed and validated snapshot; do not rewrite this one.
