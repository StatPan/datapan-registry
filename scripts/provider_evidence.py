"""Run the pinned summary CLI without publishing its diagnostics or unchecked files."""
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from tempfile import TemporaryDirectory
from urllib.parse import unquote

import jsonschema
import referencing

PROVIDERS = """qnet epost ekape emuseum forest folk garak gblib airport andong culture
    data-gg happysd i815 jeonju geoje gwanak humetro itfind korad kpx lh-ebid mafra
    myhome naqs ncpms nfqs nongsaro oneclick-law pqis seoul-bus seoul-open-data sisul
    tour uiryeong ulsan work24 latest""".split()
UNSAFE = re.compile(
    r"(?<![\w./:])/|(?<![\w./])/(?:home|users|tmp|private|root|var|mnt|volumes)/|"
    r"(?<![\w.])[a-z]:/|\bfile:|:/(?!/)|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|BEGIN [A-Z ]*PRIVATE KEY|"
    r"hf_[a-z0-9]{12,}|glpat-[a-z0-9_-]{12,}|xox[baprs]-[a-z0-9-]{10,}|"
    r"(?:sk|rk)[-_](?:live[_-]|proj-)?[a-z0-9_-]{16,}|eyJ[\w-]+\.[\w-]+\.[\w-]+|"
    r"github_pat_|gh[pousr]_[a-z0-9]{20,}|\b(?:basic|bearer|digest)\s+\S+|"
    r"://[^/\s?#]*@", re.I,
)


# Only these complete provider-specific forms use slash after punctuation.
# Never exempt an arbitrary diagnostic merely because it contains a URL.
ROUTE = re.compile(r'https?://[\w.-]+/[\w.]+(?:/#/|#\w+\|\w+\|/comm/\w+\.\w+\|\w+)')
OPERATION = re.compile(r'\w+\(\w+\)/\w+ \w+')
SENSITIVE_FIELDS = {
    'pwd', 'auth', 'token', 'accesstoken', 'refreshtoken', 'idtoken', 'password', 'passwd', 'secret',
    'clientsecret', 'apikey', 'xapikey', 'servicekey', 'authorization', 'proxyauthorization',
    'authkey', 'authapikey', 'crtfckey', 'openapikey', 'hftoken', 'authtoken', 'secretkey',
    'cookie', 'setcookie', 'credential', 'signature', 'accesskey', 'privatekey',
}


# Use the same vocabulary for structured fields and inline assignments.
SEPARATORS = re.compile(r'[\s_.+\-]+')
ASSIGNMENT = re.compile('(?:' + '|'.join(sorted(SENSITIVE_FIELDS)) + r")[\x22\x27]*[:=]")


def compact(text):
    return SEPARATORS.sub('', unicodedata.normalize('NFKC', text).casefold())


# Seoul Open Data puts the credential in the first path segment, not a
# named query parameter. Match embedded URLs in diagnostics as well.
SEOUL_KEY = re.compile(r'(?i:\bopenapi\.seoul\.go\.kr)\.?(?::[0-9]+)?/([^/?#]*)')


def checked_text(value, field=None):
    for _ in range(4):
        text = value.replace('\\', '/')
        for match in SEOUL_KEY.finditer(text):
            if match[1] not in ('sample', 'REDACTED'):
                raise ValueError
        if field == 'url' and ROUTE.fullmatch(value):
            text = text.replace('|/', '|').replace('#/', '#')
        elif field == 'operation' and OPERATION.fullmatch(value):
            text = text.replace(')/', ')')
        # Only an exact mask is safe, not a masked prefix followed by data.
        diagnostic = re.sub(r'[:=]REDACTED(?=[&#]|$)', '', text)
        if UNSAFE.search(text) or ASSIGNMENT.search(compact(diagnostic)):
            raise ValueError
        decoded = unquote(value, errors='strict')
        if decoded == value:
            return value
        value = decoded
    raise ValueError


def check(value, field=None):
    if isinstance(value, str):
        checked_text(value, field)
    elif isinstance(value, list):
        for item in value:
            check(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            normalized = compact(checked_text(key))
            if field == 'params' and item == '':  # Empty request parameter placeholders.
                continue
            if normalized in SENSITIVE_FIELDS and item != 'REDACTED':
                raise ValueError
            check(item, key)


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def load(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError
    obj = json.loads(path.read_bytes(), object_pairs_hook=unique)
    if 'provider' in obj and not re.fullmatch(r'[\w.-]*', obj['provider']):
        raise ValueError
    # Provenance labels are relative filenames, not arbitrary diagnostic text.
    for field in ('registry', 'source'):
        if field in obj and not re.fullmatch(r'[\w.-][\w./\\-]*', obj[field]):
            raise ValueError
    check(obj)
    return obj


# Generated groups are public identifiers, not free-form diagnostics.
GROUP_FIELDS = {'by_reason': 'reason', 'by_provider': 'provider', 'by_status': 'status',
                'by_endpoint_host': 'host', 'by_kind': 'kind'}


def check_summary(result):
    datetime.fromisoformat(result['generated_at'])
    for name, rows in result['groups'].items():
        field = GROUP_FIELDS[name]
        for row in rows:
            key = row['key']
            if row.get(field) != key or row.keys() - {'key', field, 'count'}:
                raise ValueError
            if field == 'reason' and re.fullmatch(r'NORMAL SERVICE|HTTP (?:에러|[1-5][0-9]{2})', key):
                continue
            pattern = r'[\w.-]+(?::[0-9]{1,5})?' if field == 'host' else r'[\w.-]+'
            if not re.fullmatch(pattern, key):
                raise ValueError


def check_vocabulary(result, baseline):
    # New public labels require a corresponding reviewed report update. A token
    # can look exactly like an identifier, even when its prefix is unknown.
    for field in ('provider', 'registry'):
        if result.get(field) != baseline.get(field):
            raise ValueError
    for group, rows in result['groups'].items():
        allowed = {row['key'] for row in baseline['groups'].get(group, [])}
        if any(row['key'] not in allowed for row in rows):
            raise ValueError


def generate(cli):
    schema, summary = [json.loads(Path(f'schemas/datapan.verification{s}.v1.schema.json').read_bytes())
                       for s in ('', '-summary')]
    registry = referencing.Registry().with_resource(schema['$id'], referencing.Resource.from_contents(schema))
    validator = jsonschema.Draft202012Validator(summary, registry=registry)
    reports = Path('reports')
    inputs = {reports / f'{name}-verification.json' for name in PROVIDERS}
    baselines = {f'{name}-verification-summary.json': load(reports / f'{name}-verification-summary.json')
                 for name in PROVIDERS}
    for path in sorted(inputs | set(reports.glob('*-verification*.json'))):
        if path.name not in baselines:
            load(path)

    # Stage outside the uploaded directory. No summary is promoted until all pass.
    destination = Path('.datapan/ci')
    with TemporaryDirectory(dir='.') as tmp:
        pending = []
        for name in PROVIDERS:
            source = reports / f'{name}-verification.json'
            output = Path(tmp) / f'{name}-verification-summary.json'
            subprocess.run([cli, 'catalog', 'verify', 'summary', '--input', str(source),
                            '--output', str(output), '--json'], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            folder = destination if name == 'latest' else destination / 'provider-summaries'
            pending.append((source, output, folder / output.name))
        # Check after the last child exits, including files written by earlier calls.
        for source, output, _ in pending:
            result = load(output)
            validator.validate(result)
            check_summary(result)
            check_vocabulary(result, baselines[output.name])
            if result.get('source') != str(source):
                raise ValueError
        for _, output, target in pending:
            target.parent.mkdir(parents=True, exist_ok=True)
            output.replace(target)


def main():
    try:
        generate(sys.argv[1])
    except Exception:
        # Exceptions can contain paths, report fragments or CLI arguments.
        print('Provider evidence validation failed', file=sys.stderr)
        return 1
    print(f'Validated {len(PROVIDERS)} provider summaries')
    return 0


if __name__ == '__main__':
    sys.exit(main())
