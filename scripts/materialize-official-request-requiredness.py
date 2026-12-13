#!/usr/bin/env python3
"""Materialize the reviewed proof into the canonical Registry (offline only)."""
import argparse
import json
import sys

from official_request_requiredness import PROOF_PATH, REGISTRY_PATH, ROOT, load_proof, require, sha256, validate_registry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--write', action='store_true')
    mode.add_argument('--check', action='store_true')
    args = parser.parse_args()
    try:
        raw = REGISTRY_PATH.read_bytes()
        registry = json.loads(raw)
        proof = load_proof()
        proof_bytes = PROOF_PATH.read_bytes()
        base_digest = json.loads(proof_bytes)['sources']['base_registry_sha256']
        if args.check:
            manifest = json.loads((ROOT / 'manifest.json').read_bytes())
            relative = PROOF_PATH.relative_to(ROOT).as_posix()
            matches = [entry for entry in manifest['artifacts'] if entry['path'] == relative]
            require(len(matches) == 1 and matches[0]['kind'] == 'provenance'
                    and matches[0]['bytes'] == len(proof_bytes) and matches[0]['sha256'] == sha256(proof_bytes),
                    'requiredness_release_manifest_proof_binding_mismatch')
        # Only the exact historical base is writable. A later snapshot can be
        # validated, but must not have new flags silently reapplied to it.
        write = args.write and sha256(raw) == base_digest
        validate_registry(registry, proof, materialize=write)
        if write:
            tmp = REGISTRY_PATH.with_suffix('.tmp')
            with tmp.open('w', encoding='utf-8') as stream:
                json.dump(registry, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write('\n')
            tmp.replace(REGISTRY_PATH)
    except (KeyError, OSError, TypeError, ValueError) as error:
        print(f'FAIL official requiredness: {error}', file=sys.stderr)
        return 1
    print('ok official requiredness canonical binding')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
