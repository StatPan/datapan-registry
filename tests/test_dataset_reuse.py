import json
import shutil
import tempfile
import unittest
from pathlib import Path

from jsonschema import ValidationError

from scripts.validate_dataset_reuse import ROOT, load_versions, validate_version


DATASET = ROOT / 'synthetic-area-counts'


def read_projection(baseline, candidate):
    """Test consumer only. Compare declarations before reading values."""
    fields = baseline['required']
    missing = sorted(fields.keys() - candidate['required'].keys())
    if missing:
        return {'status': 'incompatible', 'missing_required': missing}
    changed = sorted(key for key in fields if fields[key] != candidate['required'][key])
    if changed:
        return {'status': 'incompatible', 'type_changed': changed}
    validate_version(candidate, baseline['dataset'], candidate['version'])
    return {'status': 'compatible', 'projection': [
        {key: row[key] for key in fields} for row in candidate['rows']
    ]}


class DatasetReuseTest(unittest.TestCase):
    def setUp(self):
        self.versions = load_versions(DATASET)
        self.base = self.versions['1.0.0']
        self.a = self.versions['1.1.0']
        self.b = self.versions['2.0.0']

    def test_published_baseline_and_versions(self):
        index = json.loads((DATASET / 'index.json').read_bytes())
        self.assertEqual(index['kind'], 'synthetic_only')
        self.assertEqual(index['baseline'], '1.0.0')
        self.assertEqual(index['baseline_required'], {'area': 'string', 'count': 'integer'})
        self.assertEqual(self.base['optional'], {})
        self.assertEqual(self.a['optional'], {'unit': 'string'})
        self.assertEqual(self.b['required'], {'area': 'string'})
        self.assertEqual(self.b['optional'], {})

    def test_addition_preserves_projection(self):
        for spec in (self.base, self.a):
            self.assertEqual(read_projection(self.base, spec), {
                'status': 'compatible', 'projection': [{'area': 'A', 'count': 17}],
            })
        self.a['rows'][0]['count'] = 0
        self.assertEqual(read_projection(self.base, self.a)['projection'][0]['count'], 0)

    def test_removal_even_with_old_rows_or_optional_count(self):
        expected = {'status': 'incompatible', 'missing_required': ['count']}
        self.assertEqual(read_projection(self.base, self.b), expected)
        self.b['rows'] = self.base['rows']
        self.assertEqual(read_projection(self.base, self.b), expected)
        self.b['optional']['count'] = 'integer'
        self.assertEqual(read_projection(self.base, self.b), expected)

    def test_type_change_and_invalid_row_are_distinct(self):
        self.a['required']['count'] = 'string'
        self.assertEqual(read_projection(self.base, self.a)['type_changed'], ['count'])
        self.a['required']['count'] = 'integer'
        for row in ({'area': 'A'}, {'area': 'A', 'count': True}):
            with self.assertRaises(ValidationError):
                read_projection(self.base, self.a | {'rows': [row]})
        with self.assertRaisesRegex(ValueError, 'overlap'):
            read_projection(self.base, self.a | {'optional': {'area': 'string'}})

    def test_reject_modified_or_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy = shutil.copytree(DATASET, Path(tmp) / DATASET.name)
            path = copy / '1.0.0.json'
            path.write_bytes(path.read_bytes() + b' ')
            with self.assertRaisesRegex(ValueError, 'modified'):
                load_versions(copy)
            path.unlink()
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                load_versions(copy)
