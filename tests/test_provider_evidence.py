import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import provider_evidence as evidence


class ProviderEvidenceTests(unittest.TestCase):
    def test_nested_paths_and_credentials(self):
        for value in ['/' + root + '/example' for root in ('home', 'Users', 'tmp', 'opt')] + [
            'Z:' + r'\example', r'\\server\share', 'file:' + '///example',
            '%252Ftmp%252Fexample', 'failed: ' + str(Path.cwd()), {'token': 'example'},
        ]:
            with self.assertRaises(ValueError):
                evidence.check({'results': [value]})
        evidence.check(['reports/example.json', 'https://example.org/home/api', r'data\sample.json'])

    def test_bad_json_and_escaped_paths(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            path = Path('input.json')
            for raw in [r'{"registry":"\u002fopt\u002fexample"}', '{"x":1,"x":2}', '{']:
                path.write_text(raw)
                with self.assertRaises(ValueError):
                    evidence.load(path)

    def run_stage(self, mode):
        schemas = Path('schemas').resolve()
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            Path('schemas').symlink_to(schemas)
            Path('reports').mkdir()
            for name in ('first', 'latest', 'other'):
                source = Path(f'reports/{name}-verification.json')
                source.write_text(json.dumps({'registry': tmp if mode == 'input' and name == 'other' else 'data/x'}))
            def fake_cli(args, *, stdout, stderr, check):
                self.assertEqual((stdout, stderr, check), (subprocess.DEVNULL, subprocess.DEVNULL, True))
                if mode == 'failure':
                    raise subprocess.CalledProcessError(1, tmp)
                source = args[args.index('--input') + 1]
                output = Path(args[args.index('--output') + 1])
                obj = json.loads((schemas.parent / 'reports/latest-verification-summary.json').read_bytes())
                obj['source'] = source
                if mode == 'output' and 'latest' in source:
                    obj['registry'] = tmp
                output.write_text(json.dumps(obj))

            with (patch.object(evidence, 'PROVIDERS', ['first', 'latest']),
                  patch.object(sys, 'argv', ['stage', 'stub']),
                  patch.object(subprocess, 'run', side_effect=fake_cli) as child):
                log = io.StringIO()
                with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
                    status = evidence.main()
                self.assertEqual(child.call_count, {'input': 0, 'failure': 1}.get(mode, 2))
            self.assertEqual(log.getvalue(), 'Validated 2 provider summaries\n' if mode == 'ok'
                             else 'Provider evidence validation failed\n')
            self.assertEqual(status, int(mode != 'ok'))
            self.assertEqual(len(list(Path('.datapan/ci').rglob('*.json'))), 2 if mode == 'ok' else 0)

    def test_suppress_child_streams_and_stage_before_upload(self):
        for mode in ('ok', 'failure', 'input', 'output'):
            with self.subTest(mode=mode):
                self.run_stage(mode)
