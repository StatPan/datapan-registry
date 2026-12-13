#!/usr/bin/env python3
"""Replay one bounded negative observation without modifying the registry."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import sys
import zipfile

ARCHIVE = 'd96ec003716856d92f5b9321dcbac2ce6eb9157ec0da5d931e18642dc0c8ace3'
LIST = '2d8bf58152f04171b963f546b152a773d77902a54a85e718f8c95f9380409d3f'
CANONICAL = '6eb07efbbfa345b0a21ede2ac0a75f3795f8ea3c12781fffc25604d389e719f9'
SHADOW = 'c9f43208fd1879b364984e3dc2a306ec5897e083801982e45ee015fdf8974fe0'
REVISION = 'a22ff041959deeee4a72353d0118e3394a7552f7'
OBSERVATION = '523463caabde8e31af8493207719319447a78b98f407f46f3026b1462a468f5c'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def strict_json(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result
    return json.loads(data, object_pairs_hook=unique)


def ids(rows):
    if not isinstance(rows, list):
        raise ValueError('registry must be an array')
    result = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id']:
            raise ValueError('invalid id')
        result.append(row['id'])
    if len(result) != len(set(result)):
        raise ValueError('duplicate id')
    return set(result)


def validate(snapshot, canonical, listed, evidence):
    expected_meta = {'schema': 'catalogue-absence-snapshot/v1', 'observed_at': '2026-12-13T00:32:24Z',
                     'canonical_revision': REVISION, 'canonical_sha256': CANONICAL,
                     'archive_sha256': ARCHIVE, 'list_sha256': LIST, 'shadow_sha256': SHADOW,
                     'shadow_run_id': '49046462731', 'observation_id': OBSERVATION,
                     'list_completeness': 'unknown', 'listed_count': 12170, 'absence_count': 322,
                     'meaning': 'not_observed_in_list'}
    if not isinstance(snapshot, dict) or set(snapshot) != set(expected_meta) | {'absent_ids'}:
        raise ValueError('unknown or missing snapshot fields')
    if any(snapshot[k] != v or type(snapshot[k]) is not type(v) for k, v in expected_meta.items()):
        raise ValueError('snapshot metadata mismatch')
    absent = snapshot['absent_ids']
    if not isinstance(absent, list) or any(not isinstance(i, str) for i in absent) or absent != sorted(set(absent)):
        raise ValueError('absent IDs must be unique sorted strings')
    canonical_ids, listed_ids = ids(canonical), ids(listed)
    if len(listed_ids) != 12170 or len(absent) != 322 or set(absent) != canonical_ids - listed_ids:
        raise ValueError('set difference mismatch')
    if (evidence.get('candidate_sha256') != CANONICAL or evidence.get('list_completeness') != 'unknown'
        or evidence.get('counts', {}).get('possibly_removed') != 322
        or evidence.get('observation', {}).get('archive_sha256') != ARCHIVE
        or evidence.get('observation', {}).get('list_sha256') != LIST
        or evidence.get('observation', {}).get('observation_id') != OBSERVATION):
        raise ValueError('shadow evidence mismatch')
    per_id = evidence.get('per_id', {})
    shadow_absent = {key for key, item in per_id.items() if item.get('list_diff') == 'possibly_removed'}
    if shadow_absent != set(absent):
        raise ValueError('shadow absence mismatch')


def replay(snapshot_path, canonical_path, archive_path, shadow_path):
    canonical = Path(canonical_path).read_bytes()
    archive = Path(archive_path).read_bytes()
    shadow = Path(shadow_path).read_bytes()
    if (digest(canonical), digest(archive), digest(shadow)) != (CANONICAL, ARCHIVE, SHADOW):
        raise ValueError('input digest mismatch')
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        if z.namelist().count('candidate.registry.json') != 1:
            raise ValueError('ambiguous ZIP member')
        listed = z.read('candidate.registry.json')
    if digest(listed) != LIST:
        raise ValueError('list digest mismatch')
    validate(strict_json(Path(snapshot_path).read_bytes()), strict_json(canonical), strict_json(listed), strict_json(shadow))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('snapshot', 'canonical', 'archive', 'shadow'):
        parser.add_argument(name)
    args = parser.parse_args()
    try:
        replay(args.snapshot, args.canonical, args.archive, args.shadow)
    except (ValueError, KeyError, TypeError, OSError, zipfile.BadZipFile) as exc:
        print(f'invalid snapshot: {exc}', file=sys.stderr)
        return 1
    print('OK: 322 canonical IDs absent from 12170 listed IDs; completeness unknown')
    return 0


if __name__ == '__main__':
    sys.exit(main())
