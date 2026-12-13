"""Bind the reviewed data.go.kr query flags without treating missing as false."""
from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = ROOT / 'data/data-go-kr.registry.json'
PROOF_PATH = ROOT / 'contracts/official-request-requiredness/49090621613.json'
# Trust the reviewed extraction, not an unpinned replacement in the checkout.
PROOF_SHA256 = '5145af7fb9b17fe5a7a6c3bd7b53deac5f0c2720283124bf04aab0860bab9c65'
RIGHTS_FIELDS = ('license', 'license_type', 'lic', 'rights', 'third_party_rights',
                 'ownership_grounds', 'is_charged', 'share_scope_nm')
ADMITTED_ACCESS = {'is_charged': '무료', 'is_confirmed_for_dev_nm': '자동승인',
                   'is_confirmed_for_prod_nm': '자동승인', 'is_deleted': 'N', 'is_list_deleted': 'N',
                   'share_scope_nm': '행정/공공/민간'}
ENDPOINT = re.compile(r'https://apis\.data\.go\.kr(?:/[A-Za-z0-9_.-]+)+')


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def raw(row):
    return row.get('source', {}).get('raw', {})


def operation_key(op):
    return raw(op).get('operation_seq')


def query_params(op):
    result = {}
    folded = set()
    for param in op['request_params']:
        name = param['name']
        require(isinstance(name, str) and name and name.casefold() not in folded,
                'requiredness_parameter_name_ambiguous')
        folded.add(name.casefold())
        if param.get('location', 'query') == 'query':
            result[name] = param
    return result


def scope(dataset, op):
    """Require exact catalogue identity; exclude only derived values and volatile fields."""
    dataset_id, seq, label, endpoint = dataset['id'], operation_key(op), op['name'], op['endpoint']
    owners = (dataset, raw(dataset), op, raw(op))
    require(all(not any(owner.get(k) for k in RIGHTS_FIELDS[:5]) for owner in owners),
            'requiredness_catalogue_rights_unverified')
    require(all(raw(op).get(k) == expected for k, expected in ADMITTED_ACCESS.items()),
            'requiredness_catalogue_access_unverified')
    require(op['source']['system'] == 'data.go.kr' and raw(op)['api_type'] == 'REST'
            and raw(op)['list_id'] == dataset_id and raw(op)['operation_url'] == endpoint
            and raw(op)['operation_nm'] == label and isinstance(seq, str) and seq.isascii() and seq.isdigit()
            and all(owner.get(field, 'GET') == 'GET' for owner in (op, raw(op)) for field in ('method', 'http_method'))
            and ENDPOINT.fullmatch(endpoint) and not {'.', '..'}.intersection(endpoint.split('/')),
            'requiredness_operation_identity_changed')
    identity = ['data.go.kr', dataset_id, 'REST', 'data.go.kr', seq, endpoint, 'GET', label]
    encoded_identity = [item.encode('utf-8') for item in identity]
    operation_id = sha256(b''.join(str(len(value)).encode('ascii') + b':' + value for value in encoded_identity))
    request = [{k: v for k, v in param.items() if k != 'required'} for param in op['request_params']]
    rights = [{k: owner[k] for k in set(RIGHTS_FIELDS) | ADMITTED_ACCESS.keys() if k in owner} for owner in owners]
    digest = sha256(canonical({'operation_id': operation_id, 'request': sorted(request, key=canonical),
                               'rights': rights, 'raw_api_id': raw(op).get('id'),
                               'source_url': op['source'].get('url'), 'defaults': op.get('default_params')}))
    return operation_id, digest


def load_proof(path=PROOF_PATH, expected_sha256=None):
    content = path.read_bytes()
    require(sha256(content) == (PROOF_SHA256 if expected_sha256 is None else expected_sha256),
            'requiredness_proof_digest_mismatch')
    document = json.loads(content)
    require(document['schema_version'] == 'datapan.official-request-requiredness.v1',
            'requiredness_proof_version_mismatch')
    grouped = {}
    for item in document['operations']:
        items = grouped.setdefault(item['dataset_id'], {})
        require(item['operation_seq'] not in items, 'requiredness_duplicate_proof_operation')
        items[item['operation_seq']] = item
    return grouped


def values(dataset, op, proof):
    """Return exact bound flags; a changed identity, rights or input shape fails closed."""
    require((proof['operation_id'], proof['scope_sha256']) == scope(dataset, op),
            'requiredness_operation_scope_changed')
    params = query_params(op)
    result = {}
    for name, fact in proof['parameters'].items():
        # Booleans are exact: ``0`` and ``1`` compare equal in Python.
        require(name in params and type(fact['required']) is bool, 'requiredness_parameter_not_bound')
        result[name] = fact['required']
    return result


def validate_dataset(dataset, proofs, *, materialize=False):
    remaining = dict(proofs.get(dataset['id'], {}))
    seen = set()
    for op in dataset['operations'] if remaining else ():
        seq = operation_key(op)
        if seq in seen:
            raise ValueError('requiredness_duplicate_catalogue_operation')
        if seq not in remaining:
            continue
        seen.add(seq)
        facts = values(dataset, op, remaining.pop(seq))
        params = query_params(op)
        for name, flag in facts.items():
            param = params[name]
            if materialize and 'required' not in param:
                param['required'] = flag
            require(param.get('required') is flag, 'requiredness_canonical_flag_missing_or_conflicting')
    require(not remaining, 'requiredness_catalogue_operation_missing')


def validate_registry(registry, proofs, *, materialize=False):
    remaining = set(proofs)
    for row in registry:
        if row['id'] in proofs:
            require(row['id'] in remaining, 'requiredness_duplicate_catalogue_dataset')
            remaining.remove(row['id'])
            validate_dataset(row, proofs, materialize=materialize)
    require(not remaining, 'requiredness_catalogue_dataset_missing')


def retain_list_omissions(previous, incoming, proofs):
    """Align a list view only when the bound operation is still exact.

    The input is never changed. An explicit bool (even if conflicting) or an
    unproved field is never replaced. Missing operations cannot be restored by
    parameter evidence.
    """
    bound = proofs.get(previous['id'], {})
    if not bound or incoming['id'] != previous['id']:
        return incoming
    prior = {operation_key(op): op for op in previous['operations']}
    rows = None
    for index, op in enumerate(incoming['operations']):
        seq = operation_key(op)
        if seq not in bound or seq not in prior:
            continue
        try:
            facts = values(incoming, op, bound[seq])
            if values(previous, prior[seq], bound[seq]) != facts:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        old_params, new_params = query_params(prior[seq]), query_params(op)
        omitted = {name: flag for name, flag in facts.items()
                   if old_params[name].get('required') is flag and 'required' not in new_params[name]}
        if omitted:
            if rows is None:
                rows = list(incoming['operations'])
            enriched = deepcopy(op)
            params = query_params(enriched)
            for name, flag in omitted.items():
                params[name]['required'] = flag
            rows[index] = enriched
    return {**incoming, 'operations': rows} if rows is not None else incoming
