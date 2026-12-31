"""Validate the pinned public reuse inputs, not the release compatibility report."""

import hashlib
import json
from pathlib import Path

from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[1] / 'specs/reuse'
SCHEMA = Draft202012Validator(json.loads((ROOT / 'dataset.v1.schema.json').read_bytes()))


def validate_version(document, dataset, version):
    SCHEMA.validate(document)
    if (document['dataset'], document['version']) != (dataset, version):
        raise ValueError('dataset/version mismatch')
    required, optional = document['required'], document['optional']
    if required.keys() & optional.keys():
        raise ValueError('required and optional fields overlap')
    # Check rows against their own version, not the baseline. A breaking
    # version can still be a valid, publishable specification.
    Draft202012Validator({
        'type': 'array',
        'items': {
            'type': 'object',
            'required': list(required),
            'properties': {name: {'type': kind} for name, kind in (required | optional).items()},
            'additionalProperties': False,
        },
    }).validate(document['rows'])


def load_versions(directory):
    index = json.loads((directory / 'index.json').read_bytes())
    if index['schema_version'] != 'datapan.dataset-reuse.v1' or index['dataset'] != directory.name:
        raise ValueError('unexpected contract or dataset')
    versions = {}
    for path in sorted(directory.glob('*.json')):
        if path.name == 'index.json':
            continue
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != index['sha256'].get(path.stem):
            raise ValueError(f'unpinned or modified input: {path.name}')
        document = json.loads(raw)
        validate_version(document, directory.name, path.stem)
        versions[path.stem] = document
    if versions.keys() != index['sha256'].keys() or index['baseline'] not in versions:
        raise ValueError('incomplete version set')
    if versions[index['baseline']]['required'] != index['baseline_required']:
        raise ValueError('baseline fields differ from index')
    return versions


if __name__ == '__main__':
    datasets = sorted(path for path in ROOT.iterdir() if path.is_dir())
    if not datasets:
        raise SystemExit('no dataset specifications found')
    for dataset in datasets:
        print(dataset.name, *load_versions(dataset))
