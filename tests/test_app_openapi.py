"""Original synthetic contract tests; no network/keyring/model/repo test loading."""
import copy
import json
import unittest
from unittest.mock import patch

from dream.core.app_openapi import compile_document, OpenAPICompileError, DIALECT

BASE = 'https://api.example.test/v1'


def document(version='3.1.0'):
    return {'openapi': version, 'info': {'title': 'Synthetic API', 'version': '1'},
            'servers': [{'url': BASE}],
            'paths': {'/items/{item}': {'get': {
                'operationId': 'get_item', 'summary': 'Find an item',
                'parameters': [{'in': 'path', 'name': 'item', 'required': True,
                                'schema': {'type': 'string'}}],
                'responses': {'200': {'description': 'OK'}}}}}}


def run(doc, auth=None, base=BASE):
    return compile_document(json.dumps(doc).encode(), base, auth or {'type': 'none'})


def operation(doc):
    return doc['paths']['/items/{item}']['get']


class CompilerTests(unittest.TestCase):
    def refuse(self, doc, auth=None, base=BASE):
        with self.assertRaisesRegex(OpenAPICompileError, '^Unsupported or invalid OpenAPI document.$'):
            run(doc, auth, base)

    def test_exact_basic_catalog(self):
        out = run(document())
        self.assertEqual(out['catalogVersion'], 1)
        self.assertEqual(out['baseUrl'], BASE)
        op = out['operations'][0]
        self.assertEqual((op['id'], op['method'], op['path'], op['description'], op['readOnly']),
                         ('get_item', 'GET', '/items/{item}', 'Find an item', True))
        self.assertEqual(op['inputSchema'], {
            '$schema': DIALECT, 'type': 'object', 'properties': {'path': {
                'type': 'object', 'properties': {'item': {'type': 'string'}},
                'additionalProperties': False, 'required': ['item']}},
            'additionalProperties': False, 'required': ['path']})
        self.assertEqual(op['serialization']['parameters'], [{
            'name': 'item', 'in': 'path', 'required': True, 'style': 'simple',
            'explode': False, 'allowReserved': False, 'valueKind': 'string', 'group': 'path'}])
        self.assertIsNone(op['serialization']['body'])

    def test_canonical_base(self):
        doc = document()
        doc['servers'][0]['url'] = 'HTTPS://API.EXAMPLE.TEST:443/v1/'
        self.assertEqual(run(doc)['baseUrl'], BASE)

    def test_owner_auth_independent_of_missing_or_empty_security(self):
        for auth in ({'type': 'bearer'}, {'type': 'header', 'name': 'X-API-Key'}, {'type': 'query', 'name': 'api_key'}):
            for sec in (None, []):
                with self.subTest(auth=auth, sec=sec):
                    doc = document()
                    if sec is not None:
                        doc['security'] = sec
                    self.assertEqual(run(doc, auth)['auth']['type'], auth['type'])

    def test_declared_bearer_and_named_credentials(self):
        for scheme, auth in (({'type': 'http', 'scheme': 'bearer'}, {'type': 'bearer'}),
                             ({'type': 'apiKey', 'in': 'header', 'name': 'X-API-Key'}, {'type': 'header', 'name': 'x-api-key'}),
                             ({'type': 'apiKey', 'in': 'query', 'name': 'api_key'}, {'type': 'query', 'name': 'api_key'})):
            doc = document()
            doc['components'] = {'securitySchemes': {'selected': scheme}}
            doc['security'] = [{'selected': []}]
            self.assertEqual(run(doc, auth)['auth'], auth)
            self.refuse(doc)
            self.refuse(doc, {'type': 'query', 'name': 'wrong'})

    def test_override_parameter_and_group_namespaces(self):
        doc = document()
        path = doc['paths']['/items/{item}']
        path['parameters'] = [{'in': 'query', 'name': 'limit', 'required': True, 'schema': {'type': 'integer'}}]
        operation(doc)['parameters'] += [
            {'in': 'query', 'name': 'limit', 'schema': {'type': 'integer', 'maximum': 7}},
            {'in': 'query', 'name': 'item', 'schema': {'type': 'string'}},
            {'in': 'header', 'name': 'X-Trace', 'required': True, 'schema': {'type': 'string'}},
            {'in': 'query', 'name': 'labels', 'schema': {'type': 'array', 'items': {'type': 'string'}}}]
        op = run(doc)['operations'][0]
        inp = op['inputSchema']
        self.assertEqual(inp['required'], ['path', 'headers'])
        self.assertNotIn('required', inp['properties']['query'])
        self.assertEqual(inp['properties']['query']['properties']['limit'], {'type': 'integer', 'maximum': 7})
        self.assertEqual(inp['properties']['headers']['required'], ['x-trace'])
        labels = next(p for p in op['serialization']['parameters'] if p['name'] == 'labels')
        self.assertEqual((labels['style'], labels['explode'], labels['valueKind']), ('form', True, 'array'))

    def test_local_refs_recursive_body_and_required(self):
        doc = document()
        get = operation(doc)
        doc['paths']['/items/{item}'] = {'post': get}
        get['parameters'] = [{'$ref': '#/components/parameters/Item'}]
        get['requestBody'] = {'$ref': '#/components/requestBodies/Tree'}
        doc['components'] = {
            'parameters': {'Item': {'in': 'path', 'name': 'item', 'required': True, 'schema': {'type': 'integer'}}},
            'requestBodies': {'Tree': {'required': True, 'content': {'application/json': {'schema': {'$ref': '#/components/schemas/Tree'}}}}},
            'schemas': {'Tree': {'type': 'object', 'properties': {
                'name': {'type': 'string'}, 'children': {'type': 'array', 'items': {'$ref': '#/components/schemas/Tree'}}}, 'required': ['name']}}}
        op = run(doc)['operations'][0]
        schema = op['inputSchema']
        self.assertEqual(schema['required'], ['path', 'body'])
        self.assertEqual(schema['properties']['body'], {'$ref': '#/$defs/s0'})
        self.assertEqual(schema['$defs']['s0']['properties']['children']['items'], {'$ref': '#/$defs/s0'})
        self.assertEqual(op['serialization']['body'], {'group': 'body', 'mediaType': 'application/json', 'required': True})
        self.assertEqual(op['method'], 'POST')

    def test_mutual_recursive_definitions(self):
        doc = document()
        doc['components'] = {'schemas': {
            'A': {'type': 'object', 'properties': {'b': {'$ref': '#/components/schemas/B'}}},
            'B': {'anyOf': [{'type': 'null'}, {'$ref': '#/components/schemas/A'}]}}}
        op = operation(doc)
        doc['paths']['/items/{item}'] = {'post': op}
        op['requestBody'] = {'content': {'application/json': {'schema': {'$ref': '#/components/schemas/A'}}}}
        compiled = run(doc)['operations'][0]['inputSchema']
        self.assertEqual(len(compiled['$defs']), 2)
        import jsonschema
        validator = jsonschema.Draft202012Validator(compiled)
        self.assertEqual(list(validator.iter_errors({'path': {'item': 'x'}, 'body': {'b': None}})), [])

    def test_nullable_and_exclusive_30(self):
        doc = document('3.0.3')
        post = operation(doc)
        doc['paths']['/items/{item}'] = {'patch': post}
        post['requestBody'] = {'content': {'application/json': {'schema': {
            'type': 'number', 'nullable': True, 'minimum': 0, 'exclusiveMinimum': True,
            'maximum': 10, 'exclusiveMaximum': False}}}}
        schema = run(doc)['operations'][0]['inputSchema']['properties']['body']
        self.assertEqual(schema, {'type': ['number', 'null'], 'exclusiveMinimum': 0, 'maximum': 10})
        self.assertNotIn('body', run(doc)['operations'][0]['inputSchema']['required'])

    def test_all_supported_methods(self):
        doc = document()
        template = operation(doc)
        doc['paths'] = {'/items': {m: {**copy.deepcopy(template), 'operationId': m, 'parameters': []} for m in ['get', 'post', 'put', 'patch', 'delete']}}
        self.assertEqual({o['method'] for o in run(doc)['operations']}, {'GET','POST','PUT','PATCH','DELETE'})

    def test_malformed_json_fixed_errors(self):
        for raw in (b'{', b'{"openapi":"3.1.0","openapi":"3.1.0"}', b'{"x":NaN}',
                    b'{"x":1e999}', b'{"x":"\\ud800"}', b'{"x":Infinity}', b'\xff',
                    b'[' * 34 + b'0' + b']' * 34, b' ' * (2*1024*1024 + 1)):
            with self.subTest(raw=raw[:30]):
                with self.assertRaisesRegex(OpenAPICompileError, '^Unsupported or invalid OpenAPI document.$'):
                    compile_document(raw, BASE, {'type': 'none'})

    def test_bad_paths(self):
        for path in ('//evil.test/x', '/a/../x', '/%2e%2e/x', '/x?token=s', '/x#frag', '/a\\x', '/{x}/{x}', '/{bad name}', '/{x', '/x\r\nHeader:y'):
            doc = document()
            doc['paths'] = {path: doc['paths']['/items/{item}']}
            self.refuse(doc)

    def test_exact_path_matching(self):
        for mutate in ('missing', 'extra', 'not_required'):
            doc = document()
            ps = operation(doc)['parameters']
            if mutate == 'missing':
                ps.clear()
            elif mutate == 'extra':
                ps.append({'in': 'path', 'name': 'extra', 'required': True, 'schema': {'type': 'string'}})
            else:
                ps[0]['required'] = False
            self.refuse(doc)

    def test_base_server_refusals(self):
        for base in ('https://u:p@api.example.test/v1', 'https://api.example.test/v1?x=y', 'https://api.example.test/%76', 'https://api.example.test:0/v1', 'file:///tmp/a', 'https://api.example.test/v1#x'):
            self.refuse(document(), base=base)
        doc = document()
        for server in ({'url': BASE, 'variables': {}}, {'url': 'https://different.example.test/v1'}, {'url': '/v1'}):
            doc['servers'] = [server]
            self.refuse(doc)
        doc = document()
        operation(doc)['servers'] = [{'url': BASE}]
        self.refuse(doc)

    def test_headers_query_credentials_and_transport(self):
        for name in ('Authorization', 'x-api-key', 'Cookie', 'Set-Cookie', 'Host', 'Content-Type', 'Content-Length', 'X-Forwarded-For', 'Sec-Fetch-Site', 'X-Token', 'a\r\nx'):
            doc = document()
            operation(doc)['parameters'].append({'name': name, 'in': 'header', 'schema': {'type': 'string'}})
            self.refuse(doc)
        for name in ('access_token', 'password', 'api_key'):
            doc = document()
            operation(doc)['parameters'].append({'name': name, 'in': 'query', 'schema': {'type': 'string'}})
            self.refuse(doc)
        doc = document()
        operation(doc)['parameters'].append({'name': 'session', 'in': 'query', 'schema': {'type': 'string'}})
        self.refuse(doc, {'type': 'query', 'name': 'session'})

    def test_duplicate_header_case_and_parameters(self):
        doc = document()
        operation(doc)['parameters'] += [{'name': x, 'in': 'header', 'schema': {'type': 'string'}} for x in ['X-Trace', 'x-trace']]
        self.refuse(doc)
        doc = document()
        operation(doc)['parameters'] *= 2
        self.refuse(doc)

    def test_serialization_refusals(self):
        for changes in ({'style': 'matrix'}, {'allowReserved': True}, {'allowEmptyValue': True}, {'in': 'cookie'},
                        {'schema': {'type': 'object'}}, {'schema': {'type': 'array', 'items': {'type': 'string'}}},
                        {'schema': {'type': ['string', 'null']}}, {'required': 1}, {'explode': 'yes'}):
            doc = document()
            operation(doc)['parameters'][0].update(changes)
            self.refuse(doc)
        doc = document()
        operation(doc)['parameters'].append({'in': 'query', 'name': 'q', 'explode': False, 'schema': {'type': 'string'}})
        self.refuse(doc)

    def test_identifier_and_route_collisions(self):
        doc = document()
        doc['paths']['/other'] = {'get': {**copy.deepcopy(operation(doc)), 'parameters': []}}
        self.refuse(doc)
        operation(doc)['operationId'] = 'get item'
        self.refuse(doc)
        doc = document()
        doc['paths']['/items/{other}'] = {'get': {**copy.deepcopy(operation(doc)), 'operationId': 'other'}}
        self.refuse(doc)

    def test_operation_limit_is_refusal_not_truncation(self):
        doc = document()
        template = copy.deepcopy(operation(doc))
        template['parameters'] = []
        doc['paths'] = {f'/p{i}': {'get': {**template, 'operationId': f'get_{i}'}} for i in range(100)}
        self.assertEqual(len(run(doc)['operations']), 100)
        doc['paths']['/p0']['post'] = {**template, 'operationId': 'post_extra'}
        self.refuse(doc)

    def test_remote_missing_and_wrong_kind_refs(self):
        for ref in ('https://secret.example.test/schema', '#/components/schemas/Absent', '#/components/parameters/X', '#/components/schemas/a~1b'):
            doc = document()
            operation(doc)['parameters'][0]['schema'] = {'$ref': ref}
            self.refuse(doc)
        doc = document()
        doc['components'] = {'schemas': {'Unused': {'$ref': 'https://example.test/s'}}}
        self.assertEqual(len(run(doc)['operations']), 1)

    def test_reference_cycles_rejected_unless_instance_consuming(self):
        for schemas in ({'A': {'$ref': '#/components/schemas/A'}},
                        {'A': {'allOf': [{'$ref': '#/components/schemas/B'}]}, 'B': {'$ref': '#/components/schemas/A'}}):
            doc = document()
            doc['components'] = {'schemas': schemas}
            operation(doc)['parameters'][0]['schema'] = {'$ref': '#/components/schemas/A'}
            self.refuse(doc)
        for kind in ('parameters', 'requestBodies'):
            doc = document()
            doc['components'] = {kind: {'A': {'$ref': f'#/components/{kind}/A'}}}
            if kind == 'parameters':
                operation(doc)['parameters'] = [{'$ref': '#/components/parameters/A'}]
            else:
                op = operation(doc)
                doc['paths']['/items/{item}'] = {'post': op}
                op['requestBody'] = {'$ref': '#/components/requestBodies/A'}
            self.refuse(doc)

    def test_dialect_and_executable_constructs(self):
        for key, value in (('$id', 'https://example.test/s'), ('$dynamicRef', '#x'), ('pattern', '(a+)+'), ('contentEncoding', 'base64')):
            doc = document()
            operation(doc)['parameters'][0]['schema'][key] = value
            self.refuse(doc)
        for key, value in (('callbacks', {}), ('servers', [])):
            doc = document()
            operation(doc)[key] = value
            self.refuse(doc)
        doc = document()
        doc['jsonSchemaDialect'] = 'http://json-schema.org/draft-07/schema#'
        self.refuse(doc)

    def test_bad_schema_keyword_types(self):
        for change in ({'type': 1}, {'type': ['string','string']}, {'minimum': True}, {'exclusiveMinimum': False}, {'required': [1]}, {'maxLength': -1}, {'enum': []}, {'additionalProperties': 2}, {'nullable': True}, {'readOnly': True, 'writeOnly': True}):
            doc = document()
            operation(doc)['parameters'][0]['schema'].update(change)
            self.refuse(doc)

    def test_json_body_only_and_get_body_refusal(self):
        for content in ({'text/plain': {'schema': {'type': 'string'}}}, {'application/json': {'schema': {'type': 'object'}, 'encoding': {}}}):
            doc = document()
            op = operation(doc)
            doc['paths']['/items/{item}'] = {'post': op}
            op['requestBody'] = {'content': content}
            self.refuse(doc)
        doc = document()
        operation(doc)['requestBody'] = {'content': {'application/json': {'schema': {'type': 'object'}}}}
        self.refuse(doc)

    def test_security_ambiguity_and_secret_descriptor(self):
        for security in ([{'a': []}, {'b': []}], [{'a': [], 'b': []}], [{'a': ['scope']}], None):
            doc = document()
            doc['security'] = security
            self.refuse(doc, {'type': 'bearer'})
        for auth in ({'type': 'bearer', 'value': 'SENTINEL'}, {'type': 'none', 'name': 'SENTINEL'}, {'type': 'header', 'name': 'Host'}, {'type': 'query', 'name': 'q&secret=x'}):
            self.refuse(document(), auth)

    def test_whole_document_rejected_when_later_operation_invalid(self):
        doc = document()
        doc['paths']['/second'] = {'post': {'operationId': 'second', 'responses': {'200': {'description': 'OK'}}, 'callbacks': {}}}
        self.refuse(doc)

    def test_response_metadata_refs_and_vendor_annotations_ignored(self):
        doc = document()
        doc['x-provider-info'] = {'untrusted': 'no actions'}
        operation(doc)['x-command'] = 'never executed'
        operation(doc)['parameters'][0]['schema']['x-example'] = {'$ref': 'https://ignored.example.test'}
        doc['components'] = {
            'schemas': {'Output': {'type': 'string', 'pattern': '.*'}},
            'responses': {'Success': {
                'description': 'OK', 'headers': {'Trace': {'$ref': '#/components/headers/Trace'}},
                'links': {'Next': {'$ref': '#/components/links/Next'}},
                'content': {'application/json': {'schema': {'$ref': '#/components/schemas/Output'}}}}},
            'headers': {'Trace': {'schema': {'type': 'string'}}},
            'links': {'Next': {'operationRef': 'https://ignored.example.test/action'}}}
        operation(doc)['responses'] = {'200': {'$ref': '#/components/responses/Success'}}
        out = run(doc)
        self.assertEqual(out['operations'][0]['inputSchema'], run(document())['operations'][0]['inputSchema'])
        self.assertNotIn('x-command', json.dumps(out))
        doc['components']['responses']['Success']['content']['application/json']['schema']['$ref'] = '#/components/schemas/Missing'
        self.refuse(doc)

    def test_response_sample_ref_literals_and_request_property_named_ref(self):
        doc = document()
        op = operation(doc)
        doc['paths']['/items/{item}'] = {'post': op}
        op['requestBody'] = {'content': {'application/json': {'schema': {'$ref': '#/components/schemas/Envelope'}}}}
        doc['components'] = {'schemas': {'Envelope': {
            'type': 'object', 'properties': {'$ref': {'type': 'string'}},
            'example': {'$ref': 'a literal example value'}}}}
        self.assertEqual(run(doc)['operations'][0]['inputSchema']['$defs']['s0']['properties'], {'$ref': {'type': 'string'}})

    def test_readonly_request_schema_refuses_without_weakened_required(self):
        doc = document()
        operation(doc)['parameters'][0]['schema']['readOnly'] = True
        self.refuse(doc)

    def test_extra_servers_and_nonexecuting_info_do_not_broaden_target(self):
        doc = document()
        doc['servers'].append({'url': 'https://other.example.test/v2'})
        doc['info']['license'] = {'name': 'Synthetic'}
        doc['tags'] = [{'name': 'items', 'externalDocs': {'url': 'https://docs.example.test'}}]
        out = run(doc)
        self.assertEqual(out['baseUrl'], BASE)
        self.assertNotIn('other.example.test', json.dumps(out))

    def test_recursive_schema_real_validation(self):
        import jsonschema
        doc = document()
        op = operation(doc)
        doc['paths']['/items/{item}'] = {'post': op}
        op['requestBody'] = {'required': True, 'content': {'application/json': {'schema': {'$ref': '#/components/schemas/Node'}}}}
        doc['components'] = {'schemas': {'Node': {'type': 'object', 'properties': {
            'value': {'type': 'integer'}, 'next': {'$ref': '#/components/schemas/Node'}}, 'required': ['value'], 'additionalProperties': False}}}
        schema = run(doc)['operations'][0]['inputSchema']
        jsonschema.Draft202012Validator.check_schema(schema)
        validator = jsonschema.Draft202012Validator(schema)
        self.assertEqual(list(validator.iter_errors({'path': {'item': 'a'}, 'body': {'value': 1, 'next': {'value': 2}}})), [])
        self.assertTrue(list(validator.iter_errors({'path': {'item': 'a'}, 'body': {'value': 1, 'next': {'value': 'bad'}}})))

    def test_malformed_public_arguments_are_sanitized(self):
        for auth in ({1: 'secret'}, [], None, {'type': []}):
            with self.assertRaisesRegex(OpenAPICompileError, '^Unsupported or invalid OpenAPI document.$'):
                compile_document(json.dumps(document()).encode(), BASE, auth)

    def test_effective_security_override_or_optional_and_unused_components(self):
        doc = document()
        doc['components'] = {'securitySchemes': {
            'OAuth': {'type': 'oauth2', 'flows': {'authorizationCode': {}}},
            'Bearer': {'type': 'http', 'scheme': 'bearer'},
            'Key': {'type': 'apiKey', 'in': 'query', 'name': 'api_key'}},
            'schemas': {'Unused': {'$dynamicRef': 'https://unused.example.test/schema'}}}
        doc['security'] = [{'OAuth': ['read']}]
        operation(doc)['security'] = []
        self.assertEqual(len(run(doc)['operations']), 1)
        operation(doc)['security'] = [{'OAuth': ['read']}, {'Bearer': []}]
        self.assertEqual(run(doc, {'type': 'bearer'})['auth'], {'type': 'bearer'})
        self.refuse(doc)
        operation(doc)['security'] = [{'Key': []}, {'Bearer': []}]
        self.assertEqual(run(doc, {'type': 'query', 'name': 'api_key'})['auth']['type'], 'query')
        operation(doc)['security'] = [{}, {'OAuth': ['read']}]
        self.assertEqual(len(run(doc)['operations']), 1)
        operation(doc)['security'] = [{'Key': [], 'Bearer': []}]
        self.refuse(doc, {'type': 'bearer'})
        del operation(doc)['security']
        self.refuse(doc, {'type': 'bearer'})

    def test_output_and_expansion_limits(self):
        doc = document()
        schema = {'type': 'string', 'enum': ['x' * (1024*1024)]}
        operation(doc)['parameters'][0]['schema'] = schema
        self.refuse(doc)
        with patch('dream.core.app_openapi.MAX_EXPANDED_NODES', 2):
            self.refuse(document())
        with patch('dream.core.app_openapi.MAX_SCHEMA_NODES', 0):
            self.refuse(document())

    def test_real_node_and_repeated_body_byte_budgets(self):
        doc = document()
        doc['x-large'] = [0] * 100_001
        self.refuse(doc)
        doc = document()
        template = copy.deepcopy(operation(doc))
        template['parameters'] = []
        template['requestBody'] = {'$ref': '#/components/requestBodies/Large'}
        doc['components'] = {'requestBodies': {'Large': {'content': {'application/json': {
            'schema': {'type': 'string', 'enum': ['a' * 20_000]}}}}}}
        doc['paths'] = {f'/p{i}': {'post': {**template, 'operationId': f'post_{i}'}} for i in range(60)}
        self.refuse(doc)

    def test_31_union_body_and_optional_defaults_not_invented(self):
        import jsonschema
        doc = document()
        op = operation(doc)
        doc['paths']['/items/{item}'] = {'put': op}
        op['requestBody'] = {'content': {'application/json': {'schema': {
            'type': ['string', 'null'], 'default': 'sample', 'examples': ['sample'], 'maxLength': 5}}}}
        schema = run(doc)['operations'][0]['inputSchema']
        self.assertEqual(schema['properties']['body'], {'type': ['string', 'null'], 'maxLength': 5})
        validator = jsonschema.Draft202012Validator(schema)
        self.assertEqual(list(validator.iter_errors({'path': {'item': 'x'}, 'body': None})), [])
        self.assertTrue(list(validator.iter_errors({'path': {'item': 'x'}, 'body': 'too-long'})))

    def test_no_runtime_io_during_compile_and_repeat_determinism(self):
        doc = document()
        expected = run(doc)
        with patch('builtins.open', side_effect=AssertionError('I/O')), patch('socket.socket', side_effect=AssertionError('network')):
            self.assertEqual(run(doc), expected)
            self.assertEqual(run(doc), expected)
        self.assertEqual(doc, document())

    def test_normalized_schemas_validate_real_instances(self):
        # Optional installed dependency only; no retrieve/resolver/network calls.
        import jsonschema
        doc = document('3.0.3')
        op = operation(doc)
        doc['paths']['/items/{item}'] = {'post': op}
        op['requestBody'] = {'required': True, 'content': {'application/json': {'schema': {
            'type': 'number', 'nullable': True, 'minimum': 0, 'exclusiveMinimum': True}}}}
        schema = run(doc)['operations'][0]['inputSchema']
        jsonschema.Draft202012Validator.check_schema(schema)
        validator = jsonschema.Draft202012Validator(schema)
        for body in (None, 0.5):
            self.assertEqual(list(validator.iter_errors({'path': {'item': 'x'}, 'body': body})), [])
        for args in ({'path': {'item': 'x'}, 'body': 0}, {'path': {'item': 'x'}}, {'path': {'item': 'x', 'extra': 1}, 'body': 1}):
            self.assertTrue(list(validator.iter_errors(args)))


if __name__ == '__main__':
    unittest.main(verbosity=2)
