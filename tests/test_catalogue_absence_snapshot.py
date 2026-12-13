import copy
import importlib.util
import json
from pathlib import Path
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('absence_snapshot', ROOT / 'scripts/validate-catalogue-absence-snapshot.py')
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)
ARCHIVE = Path('/tmp/claude-1000/s/966169286088/scratchpad/vision.xZA5jJ/list.zip')
SHADOW = Path('/home/statpan/.claude/projects/-home-statpan-workspace-datapan-hub/scratch-shadow/catalogue-shadow-49046462731-1/evidence.json')


class SnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshot = json.loads((ROOT / 'contracts/catalogue-absence-snapshots/2026-12-13.json').read_text())
        cls.canonical = json.loads((ROOT / 'data/data-go-kr.registry.json').read_text())
        if not ARCHIVE.exists() or not SHADOW.exists():
            raise unittest.SkipTest('original external evidence not available')
        with zipfile.ZipFile(ARCHIVE) as archive:
            cls.listed = json.loads(archive.read('candidate.registry.json'))
        cls.evidence = json.loads(SHADOW.read_text())

    def test_replay(self):
        module.replay(ROOT / 'contracts/catalogue-absence-snapshots/2026-12-13.json', ROOT / 'data/data-go-kr.registry.json', ARCHIVE, SHADOW)

    def test_rejects_snapshot_mutations(self):
        for field, value in [('meaning', 'deletion'), ('list_completeness', 'complete'), ('unknown', True), ('archive_sha256', 'bad'), ('canonical_sha256', 'bad'), ('shadow_sha256', 'bad')]:
            with self.subTest(field=field):
                snapshot = dict(self.snapshot, **{field: value})
                with self.assertRaises(ValueError):
                    module.validate(snapshot, self.canonical, self.listed, self.evidence)
        for absent in [self.snapshot['absent_ids'][:-1], self.snapshot['absent_ids'] + self.snapshot['absent_ids'][:1], ['unknown'] + self.snapshot['absent_ids'][1:]]:
            with self.assertRaises(ValueError):
                module.validate(dict(self.snapshot, absent_ids=absent), self.canonical, self.listed, self.evidence)

    def test_duplicate_and_shadow_mismatch(self):
        with self.assertRaises(ValueError):
            module.validate(self.snapshot, self.canonical, self.listed + self.listed[:1], self.evidence)
        evidence = copy.deepcopy(self.evidence)
        evidence['counts']['possibly_removed'] = 321
        with self.assertRaises(ValueError):
            module.validate(self.snapshot, self.canonical, self.listed, evidence)

    def test_bad_input_digest(self):
        with self.assertRaisesRegex(ValueError, 'digest'):
            module.replay(ROOT / 'contracts/catalogue-absence-snapshots/2026-12-13.json', ROOT / 'contracts/catalogue-absence-snapshots/2026-12-13.json', ARCHIVE, SHADOW)


if __name__ == '__main__':
    unittest.main()
