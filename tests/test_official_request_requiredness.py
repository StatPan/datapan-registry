import copy
import importlib
import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import official_request_requiredness as facts
from runtime_evidence_projection import operation_contract

from_swagger = importlib.import_module('build-official-request-requiredness-proof')
manifest = importlib.import_module('generate-data-go-kr-operation-manifest')
shadow = importlib.import_module('reconcile-catalogue-shadow')


class OfficialRequirednessTest(unittest.TestCase):
    def setUp(self):
        self.dataset_id = '15154966'
        self.seq = '64640'
        self.url = 'https://apis.data.go.kr/1741000/service/info'
        self.op = {'name': '조회', 'endpoint': self.url, 'response_params': [],
                   'request_params': [{'name': name} for name in ('Want', 'Skip', 'Absent', 'Malformed')],
                   'source': {'system': 'data.go.kr', 'url': 'official',
                              'raw': {**facts.ADMITTED_ACCESS, 'id': 'uddi:test', 'api_type': 'REST', 'list_id': self.dataset_id,
                                      'operation_seq': self.seq, 'operation_url': self.url, 'operation_nm': '조회'}}}
        self.dataset = {'id': self.dataset_id, 'operations': [self.op], 'source': {'raw': {'api_type': 'REST'}}}
        self.exact = {'operationId': 'info', 'summary': '조회', 'produces': ['application/json', 'application/xml'],
                      'parameters': [{'name': 'Skip', 'in': 'query', 'required': False},
                                     {'name': 'Absent', 'in': 'query'},
                                     {'name': 'Malformed', 'in': 'query', 'required': 1}]}
        self.path_item = {'get': self.exact, 'parameters': [{'name': 'Want', 'in': 'query', 'required': True}]}
        self.swagger = {'host': 'apis.data.go.kr/1741000', 'basePath': '/service', 'schemes': ['https'],
                        'paths': {'/info': self.path_item}}

    def extract(self):
        return from_swagger.facts_for_operation(self.swagger, self.url, '조회', 'info', '#/paths/~1info/get',
                                                facts.query_params(self.op))

    def proof(self):
        operation_id, scope = facts.scope(self.dataset, self.op)
        return {self.dataset_id: {self.seq: {'operation_id': operation_id, 'scope_sha256': scope,
                                             'parameters': self.extract()}}}

    def test_flags_come_from_exact_path_and_get_not_defaults(self):
        self.assertEqual(self.extract(), {
            'Want': {'required': True, 'pointer': '#/paths/~1info/parameters/0/required', 'location': 'query'},
            'Skip': {'required': False, 'pointer': '#/paths/~1info/get/parameters/0/required', 'location': 'query'},
        })
        proof = self.proof()
        facts.validate_registry([self.dataset], proof, materialize=True)
        once = copy.deepcopy(self.dataset)
        facts.validate_registry([self.dataset], proof, materialize=True)
        self.assertEqual(once, self.dataset)
        self.assertNotIn('required', self.op['request_params'][2])
        self.assertNotIn('required', self.op['request_params'][3])

    def test_wrong_case_location_and_conflicting_declarations_do_not_fill(self):
        for field in ({'name': 'want', 'in': 'query', 'required': True},
                      {'name': 'Want', 'in': 'header', 'required': True},
                      {'name': 'Want', 'in': 'query', 'required': False}):
            with self.subTest(field=field):
                self.exact['parameters'].append(field)
                self.assertNotIn('Want', self.extract())
                self.assertIn('Skip', self.extract())
                self.exact['parameters'].pop()

    def test_json_xml_alternate_route_and_duplicate_id_fail_closed(self):
        alt = {**self.exact, 'operationId': 'xml', 'produces': ['application/xml'],
               'parameters': [{'name': 'Skip', 'in': 'query', 'required': True}]}
        self.swagger['paths']['/info.xml'] = {'get': alt}
        self.assertEqual(self.extract(), {})
        alt['operationId'] = 'info'
        with self.assertRaisesRegex(ValueError, 'operation_unbound'):
            self.extract()
        del self.swagger['paths']['/info.xml']
        self.path_item['post'] = alt
        with self.assertRaisesRegex(ValueError, 'method_ambiguous'):
            self.extract()

    def test_operation_level_http_overrides_global_https(self):
        self.exact['schemes'] = ['http']
        with self.assertRaisesRegex(ValueError, 'operation_https_missing'):
            self.extract()

    def test_extra_jsonld_script_is_seen_even_with_reordered_attributes(self):
        from html import escape
        data = json.dumps({'@type': 'Dataset', '@context': 'https://schema.org', 'identifier': self.dataset_id,
                           'url': f'https://www.data.go.kr/data/{self.dataset_id}/openapi.do',
                           'isAccessibleForFree': True, 'license': from_swagger.RIGHTS})
        prefix = f'<input id="publicDataPk" value="{self.dataset_id}"><script id="rights" type="application/ld+json">'
        swagger = escape(json.dumps({'swagger': '2.0', **self.swagger}))
        doc = prefix + data + '</script><script>const swaggerJson = `' + swagger + '`;</script>'
        capture = {'swagger_byte_range': [doc.index(swagger), doc.index(swagger) + len(swagger)],
                   'rights_selector': {'byte_range': [len(prefix), len(prefix) + len(data)]},
                   'url': f'https://www.data.go.kr/data/{self.dataset_id}/openapi.do',
                   'retrieved_at': '2026-12-13T10:51:50Z'}
        self.assertEqual(from_swagger.detail(doc.encode(), self.dataset_id, capture)['swagger'], '2.0')
        extra = "<SCRIPT id='other' TYPE='application/ld+json'>{}</SCRIPT>"
        with self.assertRaisesRegex(ValueError, 'rights_selector_ambiguous'):
            from_swagger.detail((doc + extra).encode(), self.dataset_id, capture)

    def test_separate_portal_xml_branch_conflict_drops_only_affected_fact(self):
        native = {'oprtinNm': '조회', 'operationId': 'infoJson', 'reqList': [
            {'paramtrNm': 'Want', 'paramtrDivision': '필수'}, {'paramtrNm': 'Skip', 'paramtrDivision': '옵션'}]}
        mirror = {**native, 'operationId': 'infoXml', 'reqList': [
            {'paramtrNm': 'Want', 'paramtrDivision': '필수'}, {'paramtrNm': 'Skip', 'paramtrDivision': '필수'}]}
        self.swagger['swaggerOprtinVOs'] = [native, mirror]
        result = from_swagger.corroborate_mirrors(self.swagger, '조회', 'info', self.extract())
        self.assertEqual(set(result), {'Want'})
        self.assertEqual(len(result['Want']['corroborating_pointers']), 2)

    def test_unsupported_conditional_schema_does_not_publish_flag(self):
        self.exact['parameters'][0]['schema'] = {'oneOf': [{'type': 'string'}, {'type': 'integer'}]}
        self.assertNotIn('Skip', self.extract())
        self.assertIn('Want', self.extract())
        self.exact['oneOf'] = [{'required': ['Want']}, {'required': ['Skip']}]
        self.assertEqual(self.extract(), {})

    def test_official_mirror_only_conditions_exclude_omission(self):
        row = {'bucket': 'all_optional', 'projected_params': {'Skip': {'required': False}}}
        for phrase in ('다른 필드와 함께 필수', 'A 또는 B 중 하나는 필수', 'A와 B 중 택일'):
            with self.subTest(phrase=phrase):
                self.swagger['swaggerOprtinVOs'] = [{'operationId': 'info', 'oprtinNm': '조회', 'reqList': [
                    {'paramtrNm': 'Skip', 'paramtrDivision': '옵션', 'paramtrDc': phrase}]}]
                flags = self.extract()
                hints = from_swagger.conditional_hints(self.swagger, '#/paths/~1info/get', flags,
                                                       official_id='info', summary='조회')
                self.assertEqual(hints, [{'parameter': 'Skip', 'pointer': '#/swaggerOprtinVOs/0/reqList/0/paramtrDc'}])
                self.assertFalse(from_swagger.omission_candidate(row, flags, hints))
                self.assertIs(flags['Skip']['required'], False)

    def test_false_and_conditional_requirement_are_distinct(self):
        proof = json.loads(facts.PROOF_PATH.read_bytes())
        selected = next(x for x in proof['operations'] if x['dataset_id'] == '15156866' and x['operation_seq'] == '65762')
        self.assertFalse(selected['parameters']['latitude']['required'])
        self.assertFalse(selected['parameters']['longitude']['required'])
        self.assertEqual({x['parameter'] for x in selected['conditional_requirement_hint']}, {'latitude', 'longitude'})
        self.assertNotIn(selected['operation_id'], proof['offline_omission_candidate_operation_ids'])
        self.exact['parameters'][0]['description'] = '좌표 검색 시 longitude와 함께 필수'
        self.assertEqual(from_swagger.conditional_hints(self.swagger, '#/paths/~1info/get', self.extract()),
                         [{'parameter': 'Skip', 'pointer': '#/paths/~1info/get/parameters/0/description'}])

    def test_scope_drift_does_not_reuse_requiredness(self):
        proof = self.proof()
        for delta in ({'name': 'Other'}, {'endpoint': self.url + '/json'}, {'http_method': 'POST'},
                      {'request_params': [{'name': 'want'}]}, {'default_params': {'Want': 'anything'}},
                      {'third_party_rights': True}):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                variants = {**self.dataset, 'operations': [{**self.op, **delta}]}
                facts.validate_dataset(variants, proof, materialize=True)
        variant = copy.deepcopy(self.dataset)
        variant['operations'][0]['source']['raw']['operation_seq'] = '1'
        with self.assertRaisesRegex(ValueError, 'operation_missing'):
            facts.validate_dataset(variant, proof, materialize=True)

    def test_rights_gate(self):
        for field, value in [('third_party_rights', True), ('lic', '05'), ('license_type', 'kogl_4')]:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'rights_unverified'):
                facts.scope({**self.dataset, field: value}, self.op)

    def test_manual_or_paid_scope_cannot_reuse_proof(self):
        for field, value in [('is_charged', '유료'), ('is_confirmed_for_prod_nm', '심의승인')]:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'access_unverified'):
                copy_op = copy.deepcopy(self.op)
                copy_op['source']['raw'][field] = value
                facts.scope(self.dataset, copy_op)

    def test_tampered_bytes_or_canonical_bool_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / 'tampered.json'
            path.write_bytes(b'{}')
            with self.assertRaisesRegex(ValueError, 'proof_digest_mismatch'):
                facts.load_proof(path)
            with self.assertRaisesRegex(ValueError, 'input_digest_mismatch'):
                from_swagger.checked(path, facts.sha256(b'unchanged'))
        proof = self.proof()
        self.op['request_params'][0]['required'] = 1
        with self.assertRaisesRegex(ValueError, 'flag_missing_or_conflicting'):
            facts.validate_dataset(self.dataset, proof, materialize=True)

    def test_shadow_ignores_only_proved_omissions(self):
        proof = self.proof()
        upstream = copy.deepcopy(self.dataset)
        facts.validate_dataset(self.dataset, proof, materialize=True)
        self.assertEqual(shadow.list_diff({self.dataset_id: self.dataset}, {self.dataset_id: upstream},
                                          requiredness=proof), {})
        self.assertNotIn('required', upstream['operations'][0]['request_params'][0])
        upstream['operations'][0]['request_params'][1]['required'] = True
        self.assertEqual(shadow.list_diff({self.dataset_id: self.dataset}, {self.dataset_id: upstream},
                                          requiredness=proof), {self.dataset_id: 'changed'})
        upstream['operations'].clear()
        self.assertEqual(facts.retain_list_omissions(self.dataset, upstream, proof)['operations'], [])

    def test_conditional_even_when_all_projected_flags_are_false_is_not_shortlisted(self):
        row = {'bucket': 'all_optional', 'projected_params': {'Skip': {'required': False}}}
        self.assertTrue(from_swagger.omission_candidate(row, self.extract(), []))
        self.exact['parameters'][0]['description'] = 'Required if coordinates are provided'
        hints = from_swagger.conditional_hints(self.swagger, '#/paths/~1info/get', self.extract())
        self.assertFalse(from_swagger.omission_candidate(row, self.extract(), hints))
        self.assertFalse(from_swagger.omission_candidate(row, {}, []))

    def test_shadow_preserves_flags_on_unrelated_verified_list_update(self):
        proof = self.proof()
        upstream = copy.deepcopy(self.dataset)
        upstream['source']['raw']['desc'] = 'new catalogue description'
        facts.validate_dataset(self.dataset, proof, materialize=True)
        detail = {'kind': 'rest', 'operations': [{'url': self.url, 'verified_url': self.url, 'method': 'GET'}]}
        with tempfile.TemporaryDirectory() as folder:
            result = shadow.reconcile(
                pathlib.Path(folder), {self.dataset_id: self.dataset}, {self.dataset_id: upstream},
                {'collection': {'complete': True}, 'snapshot': {'records': 1}},
                {'observation_id': 'test', 'observed_at': '2026-12-13T10:51:50Z'},
                'baseline', 1, fetch=lambda *a, **kw: detail, fresh=True, requiredness=proof,
            )
            self.assertEqual(result['per_id'][self.dataset_id]['disposition'], 'verified_update')
            candidate = json.loads((pathlib.Path(folder) / 'candidate.registry.json').read_bytes())
            facts.validate_registry(candidate, proof)
            self.assertEqual(candidate[0]['operations'], self.dataset['operations'])

    def test_projection_changes_parameter_binding_not_approval_or_identity(self):
        proof = self.proof()
        original = manifest.build([self.dataset])['operations'][0]
        pre = operation_contract(self.dataset, self.op, 0, original)
        facts.validate_dataset(self.dataset, proof, materialize=True)
        fresh = manifest.build([self.dataset])['operations'][0]
        post = operation_contract(self.dataset, self.op, 0, fresh)
        for field in ['operation_id', 'provenance', 'transport', 'call_readiness', 'eligibility']:
            self.assertEqual(original[field], fresh[field])
        self.assertEqual(original['requirements']['approval_parameter_names'],
                         fresh['requirements']['approval_parameter_names'])
        self.assertNotEqual(pre['parameter_contract_sha256'], post['parameter_contract_sha256'])
        self.assertNotEqual(pre['contract_sha256'], post['contract_sha256'])
        self.assertEqual(pre['source_identity_sha256'], post['source_identity_sha256'])
        self.assertEqual(pre['method_action_sha256'], post['method_action_sha256'])

    def test_checked_in_proof_has_unique_capture_bound_operation_ids(self):
        proof = facts.load_proof()
        document = json.loads(facts.PROOF_PATH.read_bytes())
        self.assertEqual(len(proof), 246)
        self.assertEqual(set(document['captures']), set(proof))
        ops = document['operations']
        self.assertEqual(len({op['operation_id'] for op in ops}), len(ops))
        self.assertEqual(len(ops), 435)
        self.assertEqual(sum(len(op['parameters']) for op in ops), 4336)


if __name__ == '__main__':
    unittest.main()
