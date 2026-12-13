#!/usr/bin/env python3
"""Rebuild the reviewed projection from digest-pinned #970 inputs and local captures."""
from __future__ import annotations

import argparse
import datetime
import json
import re
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path

from official_request_requiredness import canonical, query_params, require, scope, sha256
from operation_document_evidence import _inline_swagger, _json_load_no_duplicates, _json_pointer_child, _parse_html

from runtime_evidence_projection import operation_contract

AUDIT_SHA256 = '1c56b02ef427fa6dfd7fa4519110599cef7aace677231323ce1b259acaab4f82'
OPERATIONS_SHA256 = '72c61d5cfaa9c699e09b7d5d34353812ac1536af58ad11705037d8d343c9f4fb'
RIGHTS = {'@type': 'CreativeWork', 'name': '이용허락범위 제한 없음',
          'url': 'https://www.data.go.kr/ugs/selectPortalPolicyView.do'}
METHODS = {'get', 'head', 'post', 'put', 'patch', 'delete', 'options', 'trace'}


CONDITIONAL = re.compile(
    r'(?:함께|동시에|중\s*(?:하나|한\s*개)(?:는|가|를)?|경우|때|\b시)\s*(?:입력\s*)?필수|'
    r'(?:필수|반드시)[^.\n]{0,30}(?:함께|동시에|경우|때)|'
    r'중\s*(?:택일|택\s*1)|'
    r'\brequired\s+(?:if|when|with|together)\b|\b(?:at least|exactly) one of\b', re.I,
)

BRANCH_KEYWORDS = frozenset({'oneOf', 'anyOf', 'allOf', 'not', 'if', 'then', 'else',
                             'dependencies', 'dependentRequired', 'dependentSchemas'})


def unsupported_branch(value):
    return isinstance(value, dict) and (bool(BRANCH_KEYWORDS & value.keys()) or any(
        unsupported_branch(value[key]) for key in ('schema', 'items') if key in value
    ))


class RightsScripts(HTMLParser):
    """Find JSON-LD scripts regardless of attribute order or extra attributes."""

    def __init__(self, text):
        super().__init__(convert_charrefs=False)
        self.offsets = [0, *(m.end() for m in re.finditer('\n', text))]
        self.spans = []
        self.start = None
        self.feed(text)
        self.close()

    def position(self):
        line, column = self.getpos()
        return self.offsets[line - 1] + column

    @staticmethod
    def types(attrs):
        return [str(value).split(';', 1)[0].strip().casefold() for name, value in attrs if name == 'type']

    def handle_starttag(self, tag, attrs):
        if tag == 'script' and 'application/ld+json' in self.types(attrs):
            require(self.types(attrs) == ['application/ld+json'], 'requiredness_rights_script_ambiguous')
            self.start = self.position() + len(self.get_starttag_text())

    def handle_startendtag(self, tag, attrs):
        require(tag != 'script' or 'application/ld+json' not in self.types(attrs),
                'requiredness_rights_script_ambiguous')

    def handle_endtag(self, tag):
        if tag == 'script' and self.start is not None:
            self.spans.append((self.start, self.position()))
            self.start = None


def checked(path, expected):
    data = path.read_bytes()
    require(sha256(data) == expected, 'requiredness_input_digest_mismatch')
    return data


def detail(raw, dataset_id, capture):
    document, span = _inline_swagger(raw)
    require(list(span) == capture['swagger_byte_range'], 'requiredness_swagger_selector_mismatch')
    require(_parse_html(raw).hidden.get('publicDataPk') == [dataset_id], 'requiredness_dataset_mismatch')
    text = raw.decode('utf-8')
    scripts = RightsScripts(text)
    require(len(scripts.spans) == 1 and scripts.start is None, 'requiredness_rights_selector_ambiguous')
    (start, end), = scripts.spans
    span = [len(text[:start].encode()), len(text[:end].encode())]
    rights = _json_load_no_duplicates(text[start:end])
    require(span == capture['rights_selector']['byte_range'] and rights['@type'] == 'Dataset'
            and rights['@context'] == 'https://schema.org' and rights['identifier'] == dataset_id
            and rights['url'] == capture['url'] == f'https://www.data.go.kr/data/{dataset_id}/openapi.do'
            and rights.get('isAccessibleForFree') is True and rights.get('license') == RIGHTS,
            'requiredness_source_rights_unverified')
    require(re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', capture['retrieved_at']),
            'requiredness_invalid_retrieval_time')
    datetime.datetime.fromisoformat(capture['retrieved_at'])
    return document


def branch_stem(path):
    return re.sub(r'(?i)(?:[./_-]?(?:json|xml))$', '', path).casefold()


def facts_for_operation(document, endpoint, summary, official_id, operation_pointer, names):
    host, base = document.get('host'), document.get('basePath', '')
    require(isinstance(host, str) and re.fullmatch(r'apis\.data\.go\.kr(?:/[A-Za-z0-9_.-]+)*/?', host)
            and isinstance(base, str) and re.fullmatch(r'(?:/[A-Za-z0-9_.-]+)*/?', base)
            and isinstance(document.get('schemes'), list) and 'https' in document['schemes'],
            'requiredness_swagger_endpoint_invalid')
    prefix = f'https://{host.rstrip("/")}{base.rstrip("/")}'
    require(endpoint.startswith(prefix + '/'), 'requiredness_swagger_endpoint_mismatch')
    path = endpoint[len(prefix):]
    paths = document['paths']
    operations = [(route, method, value) for route, item in paths.items() for method, value in item.items()
                  if method.lower() in METHODS and isinstance(value, dict)]
    exact = [(route, method, value) for route, method, value in operations if route == path]
    require(len(exact) == 1 and exact[0][1] == 'get', 'requiredness_swagger_method_ambiguous')
    declaration = exact[0][2]
    pointer = _json_pointer_child('#/paths', path) + '/get'
    schemes = declaration.get('schemes', document['schemes'])
    require(isinstance(schemes, list) and 'https' in schemes and all(s in ('http', 'https') for s in schemes),
            'requiredness_swagger_operation_https_missing')
    require(pointer == operation_pointer and declaration.get('summary') == summary
            and isinstance(official_id, str) and official_id and declaration.get('operationId') == official_id
            and sum(isinstance(value.get('operationId'), str) and value['operationId'].casefold() == official_id.casefold()
                    for _, _, value in operations) == 1,
            'requiredness_swagger_operation_unbound')
    # A format-specific alias is a distinct contract. Do not project across it,
    # even when its flags happen to agree today. Multiple media types on the
    # same GET share one Swagger request table (``produces`` is response-only).
    if any(route != path and (branch_stem(route) == branch_stem(path) or
                              value.get('summary') == summary or
                              (isinstance(value.get('operationId'), str) and
                               branch_stem(value['operationId']) == branch_stem(official_id)))
           for route, _, value in operations):
        return {}
    path_item = paths[path]
    if any(unsupported_branch(owner) for owner in (document, path_item, declaration)):
        return {}
    require(set(path_item) <= {'get', 'parameters'} and '$ref' not in declaration,
            'requiredness_swagger_operation_ambiguous')
    result = {}
    occurrences = {}
    for owner, ref in ((path_item, pointer.rsplit('/', 1)[0]), (declaration, pointer)):
        params = owner.get('parameters', [])
        if not isinstance(params, list):
            return {}
        for i, param in enumerate(params):
            if not isinstance(param, dict) or '$ref' in param or not isinstance(param.get('name'), str):
                return {}  # Unresolvable declaration could shadow any parameter.
            name = param['name']
            occurrences.setdefault(name.casefold(), []).append((param, f'{ref}/parameters/{i}/required'))
    for name, registry_param in names.items():
        declarations = occurrences.get(name.casefold(), [])
        if not declarations:
            continue
        if (any(param['name'] != name or param.get('in') != 'query' or type(param.get('required')) is not bool
                or unsupported_branch(param)
                or ('type' in registry_param and registry_param['type'] != param.get('type'))
                for param, _ in declarations) or len({p['required'] for p, _ in declarations}) != 1):
            continue
        # Any duplicate is conservatively ambiguous, even if equal.
        if len(declarations) == 1:
            (param, ref), = declarations
            result[name] = {'required': param['required'], 'location': 'query', 'pointer': ref}
    return result


def resolve_pointer(document, pointer):
    value = document
    for token in pointer.removeprefix('#/').split('/'):
        key = token.replace('~1', '/').replace('~0', '~')
        value = value[int(key) if isinstance(value, list) else key]
    return value


def corroborate_mirrors(document, summary, official_id, flags):
    """Check all matching portal request-table branches, where present."""
    branches = document.get('swaggerOprtinVOs', [])
    require(isinstance(branches, list), 'requiredness_swagger_mirror_malformed')
    confirmed = dict(flags)
    refs = {}
    for i, branch in enumerate(branches):
        if not isinstance(branch, dict):
            return {}
        branch_id = branch.get('operationId')
        if not isinstance(branch_id, str) or branch_stem(branch_id) != branch_stem(official_id):
            continue
        branch_rows = branch.get('reqList')
        if branch.get('oprtinNm') != summary or not isinstance(branch_rows, list):
            return {}
        for name, fact in flags.items():
            candidates = [(j, p) for j, p in enumerate(branch_rows) if isinstance(p, dict)
                          and isinstance(p.get('paramtrNm'), str) and p['paramtrNm'].casefold() == name.casefold()]
            if len(candidates) != 1:
                confirmed.pop(name, None)
                continue
            index, param = candidates[0]
            mirrored = {'필수': True, '옵션': False}.get(param.get('paramtrDivision'))
            if param['paramtrNm'] != name or mirrored is not fact['required']:
                confirmed.pop(name, None)
            else:
                refs.setdefault(name, []).append(f'#/swaggerOprtinVOs/{i}/reqList/{index}/paramtrDivision')
    return {name: {**fact, **({'corroborating_pointers': refs[name]} if name in refs else {})}
            for name, fact in confirmed.items()}


def conditional_hints(document, operation_pointer, flags, *, official_id=None, summary=None):
    pointers = [(None, f'{operation_pointer}/description')]
    pointers.extend((name, fact['pointer'].removesuffix('/required') + '/description') for name, fact in flags.items())
    for index, branch in enumerate(document.get('swaggerOprtinVOs', [])):
        other_id = branch.get('operationId') if isinstance(branch, dict) else None
        if not (isinstance(other_id, str) and isinstance(official_id, str)
                and branch_stem(other_id) == branch_stem(official_id) and branch.get('oprtinNm') == summary):
            continue
        base = f'#/swaggerOprtinVOs/{index}'
        pointers.append((None, f'{base}/oprtinDc'))
        request_rows = branch.get('reqList')
        if isinstance(request_rows, list):
            pointers.extend((row.get('paramtrNm'), f'{base}/reqList/{i}/paramtrDc')
                            for i, row in enumerate(request_rows) if isinstance(row, dict))
    hints = []
    for name, ref in pointers:
        try:
            text = resolve_pointer(document, ref)
        except KeyError:
            continue
        if isinstance(text, str) and CONDITIONAL.search(text):
            hints.append({'pointer': ref, **({'parameter': name} if name else {})})
    return hints


def omission_candidate(row, flags, hints):
    projected = row['projected_params']
    return not hints and bool(projected) and row['bucket'] == 'all_optional' and all(
        name in flags and flags[name]['required'] is False for name in projected
    )


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('registry', 'manifest', 'audit', 'operations', 'capture-root', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    return parser.parse_args()


def main():
    args = parse_args()
    audit = json.loads(checked(args.audit, AUDIT_SHA256))
    operations = [json.loads(line) for line in checked(args.operations, OPERATIONS_SHA256).splitlines()]
    registry = json.loads(checked(args.registry, audit['registry_sha256']))
    manifest = json.loads(checked(args.manifest, audit['manifest_sha256']))
    require(manifest['source_snapshot']['sha256'] == audit['registry_sha256'], 'requiredness_manifest_source_mismatch')
    manifest_by_id = {item['operation_id']: item for item in manifest['operations']}
    require(len(manifest_by_id) == len(manifest['operations']), 'requiredness_manifest_identity_collision')
    require(audit['capture_http_status_counts'] == {'200': audit['cohort_dataset_ids']}
            and len(audit['captures']) == audit['capture_count'] == audit['cohort_dataset_ids'],
            'requiredness_receipts_incomplete')
    registry = {row['id']: row for row in registry}
    captures = {}
    output = []
    omission_candidates = []

    @lru_cache(maxsize=1)
    def document_for(dataset_id):
        capture = audit['captures'][dataset_id]
        path = args.capture_root / 'requiredness-downloads' / dataset_id / 'page.html'
        if not path.is_file():
            path = args.capture_root / f'official-{dataset_id}' / 'page.html'
        return detail(checked(path, capture['sha256']), dataset_id, capture)

    require(len({row['identity_key'] for row in operations}) == len(operations) == audit['cohort_operations'],
            'requiredness_cohort_invalid')
    for row in operations:
        if row['rights'] != 'unrestricted_free' or row['bucket'] == 'unknown_requiredness':
            continue
        provider, dataset_id, seq = row['identity_key'].split(':')
        require(provider == 'data_go_kr' and re.fullmatch(r'[0-9]+', dataset_id), 'requiredness_cohort_identity_invalid')
        dataset = registry[dataset_id]
        (index, op), = [(i, op) for i, op in enumerate(dataset['operations'])
                        if op['source']['raw'].get('operation_seq') == seq]
        operation_id, scope_sha256 = scope(dataset, op)
        capture = audit['captures'][dataset_id]
        binding = row['binding']
        require(operation_id == row['operation_id'] and op['endpoint'] == row['endpoint']
                and binding == {'capture_dataset_id': dataset_id, 'sha256': capture['sha256'],
                                'retrieved_at': capture['retrieved_at']}, 'requiredness_audit_operation_mismatch')
        historical = manifest_by_id[operation_id]
        contract = operation_contract(dataset, op, index, historical)
        inventory = historical['requirements']['all_request_parameters']
        require(contract['contract_complete'] and contract['parameter_contract_sha256'] == row['parameter_contract_sha256']
                and historical['transport']['method'] == 'GET' and historical['transport']['action'] is None
                and historical['transport']['endpoint'] == op['endpoint']
                and [item['name'] for item in inventory] == [item['name'] for item in op['request_params']]
                and all(all(item.get(k) == param.get(k) for k in ('location', 'type', 'required'))
                        for item, param in zip(inventory, op['request_params'], strict=True)),
                'requiredness_historical_parameter_contract_mismatch')
        document = document_for(dataset_id)
        flags = facts_for_operation(document, op['endpoint'], op['name'], row['official_operation_id'],
                                    row['operation_pointer'], query_params(op))
        for name in flags.keys() & row['projected_params'].keys():
            observed, extracted = row['projected_params'][name], flags[name]
            require(observed is not None and observed['required'] is extracted['required']
                    and observed['pointer'] == extracted['pointer'], 'requiredness_projected_fact_mismatch')
        hints = conditional_hints(document, row['operation_pointer'], flags,
                                  official_id=row['official_operation_id'], summary=op['name'])
        flags = corroborate_mirrors(document, op['name'], row['official_operation_id'], flags)
        if not flags:
            continue
        if omission_candidate(row, flags, hints):
            omission_candidates.append(operation_id)
        captures[dataset_id] = capture
        output.append({'dataset_id': dataset_id, 'operation_seq': seq, 'operation_id': operation_id,
                       'scope_sha256': scope_sha256, 'official_operation_id': row['official_operation_id'],
                       'operation_pointer': row['operation_pointer'], 'parameters': flags,
                       **({'conditional_requirement_hint': hints} if hints else {})})
    result = {'schema_version': 'datapan.official-request-requiredness.v1',
              'sources': {'audit_sha256': AUDIT_SHA256, 'operations_sha256': OPERATIONS_SHA256,
                          'base_registry_sha256': audit['registry_sha256']},
              'captures': captures, 'operations': output,
              'offline_omission_candidate_operation_ids': sorted(omission_candidates)}
    args.output.write_bytes(canonical(result) + b'\n')


if __name__ == '__main__':
    main()
