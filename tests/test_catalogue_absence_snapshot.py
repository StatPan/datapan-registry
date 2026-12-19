import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('absence_snapshot', ROOT / 'scripts/validate-catalogue-absence-snapshot.py')
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = module.strict_json((ROOT / 'contracts/catalogue-absence-snapshots/2026-12-13.json').read_bytes())
        absent = self.snapshot['absent_ids']
        self.listed = [{'id': f'synthetic-{i:05}'} for i in range(12170)]
        self.canonical = [{'id': item} for item in absent] + self.listed[:10]
        self.evidence = {
            'candidate_sha256': module.CANONICAL,
            'list_completeness': 'unknown',
            'counts': {'possibly_removed': 322},
            'observation': {'archive_sha256': module.ARCHIVE, 'list_sha256': module.LIST,
                            'observation_id': module.OBSERVATION},
            'per_id': {item: {'list_diff': 'possibly_removed'} for item in absent},
        }

    def validate(self, snapshot=None, canonical=None, listed=None, evidence=None):
        module.validate(self.snapshot if snapshot is None else snapshot,
                        self.canonical if canonical is None else canonical,
                        self.listed if listed is None else listed,
                        self.evidence if evidence is None else evidence)

    def test_historical_absence_set_digest(self):
        ids = self.snapshot["absent_ids"]
        self.assertEqual(ids, sorted(set(ids)))
        payload = ("\n".join(ids) + "\n").encode("utf-8")
        self.assertEqual(hashlib.sha256(payload).hexdigest(),
                         "1c081e9c23e0568c248b4f29ab0c3941464457d94de3907998970eba18ab23ae")

    def test_synthetic_exact_difference(self):
        self.validate()

    def test_rejects_snapshot_mutations(self):
        for field, value in [('meaning', 'deletion'), ('list_completeness', 'complete'), ('unknown', True), ('archive_sha256', 'bad'), ('canonical_sha256', 'bad'), ('shadow_sha256', 'bad')]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.validate(snapshot=dict(self.snapshot, **{field: value}))
        absent = self.snapshot['absent_ids']
        for mutation in [[], absent[:-1], absent + absent[:1], ['unknown'] + absent[1:]]:
            with self.subTest(mutation=mutation[:1]), self.assertRaises(ValueError):
                self.validate(snapshot=dict(self.snapshot, absent_ids=mutation))

    def test_duplicate_ids_and_shadow_mismatch(self):
        for canonical, listed in [(self.canonical + self.canonical[:1], self.listed),
                                  (self.canonical, self.listed + self.listed[:1])]:
            with self.assertRaises(ValueError):
                self.validate(canonical=canonical, listed=listed)
        evidence = copy.deepcopy(self.evidence)
        evidence['counts']['possibly_removed'] = 321
        with self.assertRaises(ValueError):
            self.validate(evidence=evidence)

    def test_duplicate_json_keys_rejected_at_every_depth(self):
        raw = (ROOT / 'contracts/catalogue-absence-snapshots/2026-12-13.json').read_text()
        for duplicate in ['"meaning":"deletion",', '"absent_ids":[],', '"archive_sha256":"tampered",']:
            with self.subTest(duplicate=duplicate), self.assertRaisesRegex(ValueError, 'duplicate JSON key'):
                module.strict_json('{' + duplicate + raw[1:])
        with self.assertRaisesRegex(ValueError, 'duplicate JSON key'):
            module.strict_json('{"nested":{"x":1,"x":2}}')

    def test_replay_rejects_bad_digest(self):
        path = ROOT / 'contracts/catalogue-absence-snapshots/2026-12-13.json'
        with self.assertRaisesRegex(ValueError, 'digest'):
            module.replay(path, path, path, path)



if __name__ == '__main__':
    unittest.main()
