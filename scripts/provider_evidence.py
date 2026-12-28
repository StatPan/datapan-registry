"""Run the pinned summary CLI without publishing its diagnostics or unchecked files."""
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import unquote

import jsonschema
import referencing

PROVIDERS = """qnet epost ekape emuseum forest folk garak gblib airport andong culture
    data-gg happysd i815 jeonju geoje gwanak humetro itfind korad kpx lh-ebid mafra
    myhome naqs ncpms nfqs nongsaro oneclick-law pqis seoul-bus seoul-open-data sisul
    tour uiryeong ulsan work24 latest""".split()
UNSAFE = re.compile(
    r"(?:^|[\s='\"(,])(?:/|[a-z]:/|~/)|\bfile:|:/(?!/)|"
    r"(?<![\w./])/(?:home|users|tmp|private|root|var|mnt|volumes)/|"
    r"github_pat_|gh[pousr]_[a-z0-9]{20,}|bearer\s+\S+|"
    r"(?:password|token|secret|api[_-]?key)\s*[:=]\s*\S+", re.I,
)


def check(value):
    if isinstance(value, str):
        for _ in range(4):
            decoded = unquote(value)
            if decoded == value:
                break
            value = decoded
        else:
            raise ValueError
        if UNSAFE.search(value.replace('\\', '/')):
            raise ValueError
    elif isinstance(value, list):
        for item in value:
            check(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            check(key)
            if key.lower() in {'token', 'password', 'secret', 'api_key', 'authorization'} and item:
                raise ValueError
            check(item)


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def load(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError
    obj = json.loads(path.read_bytes(), object_pairs_hook=unique)
    check(obj)
    return obj


def generate(cli):
    schema, summary = [json.loads(Path(f'schemas/datapan.verification{s}.v1.schema.json').read_bytes())
                       for s in ('', '-summary')]
    registry = referencing.Registry().with_resource(schema['$id'], referencing.Resource.from_contents(schema))
    validator = jsonschema.Draft202012Validator(summary, registry=registry)
    reports = Path('reports')
    inputs = {reports / f'{name}-verification.json' for name in PROVIDERS}
    for path in sorted(inputs | set(reports.glob('*-verification*.json'))):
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
            result = load(output)
            validator.validate(result)
            if result.get('source') != str(source):
                raise ValueError
            folder = destination if name == 'latest' else destination / 'provider-summaries'
            pending.append((output, folder / output.name))
        for output, target in pending:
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
