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

    def test_embedded_paths_and_service_keys(self):
        cases = ['[' + '/example/report]', '[Z:' + r'\example]', '<%2Fexample%2Freport>',
                 'serviceKey' + '=example', {'service_key': 'example'}, {'service%4Bey': 'example'},
                 'https://example.org/?SERVICEKEY' + '%3Dexample', 'serviceKey' + '=REDACTEDsuffix',
                 'prefix|/example/report', 'prefix#/example/report', 'prefix)/example/report',
                 'Authorization: ' + 'Basic ' + 'example', 'https://user' + ':example' + '@' + 'example.org',
                 {'access_token': 'example'}, 'x-api-key' + ': example']
        for index, value in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(ValueError):
                evidence.check(value)
        evidence.check('https://example.org/?serviceKey=REDACTED&ok=1')

    def test_route_exceptions_are_field_specific(self):
        route = 'https://example.org/app#x|y|' + '/comm/example.do|z'
        for key, value in [('url', route), ('url', 'https://example.org/app/#/'),
                           ('operation', 'group(name)/read item')]:
            evidence.check({key: value})
            with self.assertRaises(ValueError):
                evidence.check({'note': value})
        for value in [route.replace('comm', 'home'), route + '%7C%2Fexample',
                      {'pwd': 'example'}, 'auth' + '=example', 'AKIA' + 'X' * 16]:
            with self.assertRaises(ValueError):
                evidence.check({'url': value})

    def test_credential_names_in_fields_and_diagnostics(self):
        for label in ['API key', 'Service\t KEY', 'Access+Key', 'x.API-key', 'api%2520key',
                      'private key', 'client secret', 'Access Token', 'api\u00a0key']:
            for value in [{label: 'example'}, 'note: ' + label + ': example', label + '%3Dexample']:
                with self.subTest(label=label), self.assertRaises(ValueError):
                    evidence.check({'reason': value})
        evidence.check({'API key': 'REDACTED'})

    def test_cli_auth_parameters_and_token_prefixes(self):
        for label in ('authKey', 'auth_key', 'auth_api_key', 'crtfc_key', 'openapiKey', 'hf_token'):
            for value in [{'params': {label: 'example'}}, {'url': 'https://example.org/?' + label + '=example'}]:
                with self.subTest(label=label), self.assertRaises(ValueError):
                    evidence.check(value)
        evidence.check({'params': {'openapiKey': ''}})
        with self.assertRaises(ValueError):
            evidence.check({'reason': 'hf_' + 'X' * 34})

    def test_summary_groups_are_identifiers_not_diagnostics(self):
        row = {'key': 'HTTP 403', 'reason': 'HTTP 403', 'count': 1}
        result = {'generated_at': '2026-01-01T00:00:00Z', 'groups': {'by_reason': [row]}}
        evidence.check_summary(result)
        for change in [{'key': 'other'}, {'host': 'extra'},
                       {'key': 'arbitrary message', 'reason': 'arbitrary message'}]:
            with self.assertRaises(ValueError), patch.dict(row, change):
                evidence.check_summary(result)

    def test_bad_json_and_escaped_paths(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            path = Path('input.json')
            for raw in [r'{"registry":"\u002fopt\u002fexample"}', '{"x":1,"x":2}',
                        '{"registry":"label|/example/report"}', '{']:
                path.write_text(raw)
                with self.assertRaises(ValueError):
                    evidence.load(path)

    def test_seoul_path_key_must_be_masked(self):
        host = 'openapi.seoul.go.kr'
        base = 'http://' + host + ':8088/'
        suffix = '/json/example/1/5'
        for key in ('sample', 'REDACTED'):
            evidence.check({'url': base + key + suffix})
        unsafe = base + 'example' + suffix
        for url in [unsafe, 'https://' + host.upper() + './example' + suffix,
                    unsafe.replace('/', '%252F'), base + 'REDACTEDsuffix' + suffix,
                    base + 'sample-extra' + suffix, base + '/example' + suffix]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                evidence.check({'reason': 'request: ' + url})
        self.run_stage('input', unsafe, field='url')
        self.run_stage('output', unsafe)

    def run_stage(self, mode, marker=None, field='reason'):
        schemas = Path('schemas').resolve()
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            Path('schemas').symlink_to(schemas)
            Path('reports').mkdir()
            for name in ('first', 'latest', 'other'):
                source = Path(f'reports/{name}-verification.json')
                row = {field: marker} if mode == 'input' and name == 'other' else {'reason': 'verified'}
                source.write_text(json.dumps({'results': [row]}))
                baseline = schemas.parent / 'reports/latest-verification-summary.json'
                Path(f'reports/{name}-verification-summary.json').write_bytes(baseline.read_bytes())

            def fake_cli(args, *, stdout, stderr, check):
                self.assertEqual((stdout, stderr, check), (subprocess.DEVNULL, subprocess.DEVNULL, True))
                if mode == 'failure':
                    raise subprocess.CalledProcessError(1, tmp)
                source = args[args.index('--input') + 1]
                output = Path(args[args.index('--output') + 1])
                obj = json.loads((schemas.parent / 'reports/latest-verification-summary.json').read_bytes())
                obj['source'] = source
                obj['groups'] = {'by_status': [{'key': 'verified', 'status': 'verified', 'count': 1}]}
                if mode == 'output' and 'latest' in source:
                    obj['groups']['by_reason'] = [{'key': marker, 'reason': marker, 'count': 1}]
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
        for mode in ('ok', 'failure'):
            with self.subTest(mode=mode):
                self.run_stage(mode)
        self.run_stage('output', 'unreviewed_identifier')
        for mode in ('input', 'output'):
            for index, marker in enumerate(['/' + 'example/file', '[' + '/example/file]',
                                            'serviceKey' + '=example', 'note|/example/file',
                                            'Basic ' + 'example', 'API key' + ': example',
                                            'auth_key' + '=example', 'hf_' + 'X' * 34]):
                with self.subTest(mode=mode, index=index):
                    self.run_stage(mode, marker)
