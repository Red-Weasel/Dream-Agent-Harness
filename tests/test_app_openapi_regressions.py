"""Focused F1/F2 regressions; original 37 tests remain byte-for-byte unchanged."""
import copy
import json
import unittest

import jsonschema
from dream.core.app_openapi import compile_document, OpenAPICompileError, DIALECT, OAS_DIALECT
from test_app_openapi import document, operation, run


class GateRegressionTests(unittest.TestCase):
    def refuse(self, doc):
        with self.assertRaisesRegex(OpenAPICompileError, '^Unsupported or invalid OpenAPI document.$'):
            run(doc)

    def body_document(self):
        doc = document()
        op = operation(doc)
        doc['paths']['/items/{item}'] = {'post': op}
        op['requestBody'] = {'content': {'application/json': {'schema': {'type': 'string', 'minLength': 2}}}}
        return doc, op['requestBody']['content']['application/json']['schema']

    def assert_string_body(self, doc):
        inp = run(doc)['operations'][0]['inputSchema']
        self.assertEqual(inp['$schema'], DIALECT)
        self.assertEqual(inp['properties']['body'], {'type': 'string', 'minLength': 2})
        jsonschema.Draft202012Validator.check_schema(inp)
        validator = jsonschema.Draft202012Validator(inp)
        self.assertEqual(list(validator.iter_errors({'path': {'item': 'x'}, 'body': 'ok'})), [])
        self.assertTrue(list(validator.iter_errors({'path': {'item': 'x'}, 'body': 'x'})))

    def test_exact_three_gate_minimal_fixtures(self):
        # Inline generic copies of the three original independent gate fixtures.
        baseline = {
            'openapi': '3.1.0', 'info': {'title': 'fixture', 'version': '1'},
            'servers': [{'url': 'https://example.test/api'}],
            'paths': {'/x': {'post': {
                'operationId': 'x', 'responses': {'200': {'description': 'ok'}},
                'requestBody': {'content': {'application/json': {
                    'schema': {'type': 'string'}}}},
            }}},
        }
        fixtures = {
            name: copy.deepcopy(baseline) for name in (
                'F1-root-default-dialect.json',
                'F1-per-schema-supported-dialect.json',
                'F2-overridden-parameter.json',
            )
        }
        fixtures['F1-root-default-dialect.json']['jsonSchemaDialect'] = (
            'https://spec.openapis.org/oas/3.1/dialect/base')
        schema_operation = fixtures['F1-per-schema-supported-dialect.json']['paths']['/x']['post']
        schema_operation['requestBody']['content']['application/json']['schema']['$schema'] = (
            'https://json-schema.org/draft/2020-12/schema')
        override_path = fixtures['F2-overridden-parameter.json']['paths']['/x']
        del override_path['post']['requestBody']
        override_path['parameters'] = [{
            'name': 'filter', 'in': 'query', 'style': 'deepObject', 'explode': True,
            'schema': {'type': 'object', 'properties': {'q': {'type': 'string'}}},
        }]
        override_path['post']['parameters'] = [{
            'name': 'filter', 'in': 'query', 'schema': {'type': 'string'},
        }]
        for filename, fixture in fixtures.items():
            with self.subTest(filename=filename):
                result = compile_document(json.dumps(fixture).encode(), 'https://example.test/api', {'type': 'none'})
                self.assertEqual(len(result['operations']), 1)
                op = result['operations'][0]
                self.assertEqual((op['id'], op['method'], op['path']), ('x', 'POST', '/x'))
                self.assertEqual(op['inputSchema']['$schema'], DIALECT)
                if filename.startswith('F1'):
                    self.assertEqual(op['inputSchema']['properties']['body'], {'type': 'string'})
                else:
                    self.assertEqual(op['inputSchema']['properties']['query']['properties'], {'filter': {'type': 'string'}})
                    self.assertEqual(op['serialization']['parameters'][0]['style'], 'form')

    def test_supported_root_and_per_schema_dialect_combinations(self):
        for root in (None, DIALECT, OAS_DIALECT):
            for local in (None, DIALECT, OAS_DIALECT):
                with self.subTest(root=root, local=local):
                    doc, body = self.body_document()
                    if root:
                        doc['jsonSchemaDialect'] = root
                    if local:
                        body['$schema'] = local
                    self.assert_string_body(doc)

    def test_unknown_and_malformed_dialects_refuse(self):
        for dialect in ('https://unknown.example.test/dialect', None, [], 3):
            for placement in ('root', 'schema'):
                with self.subTest(dialect=dialect, placement=placement):
                    doc, body = self.body_document()
                    if placement == 'root':
                        doc['jsonSchemaDialect'] = dialect
                    else:
                        body['$schema'] = dialect
                    self.refuse(doc)

    def test_30_rejects_root_and_schema_dialect_declarations(self):
        for dialect in (DIALECT, OAS_DIALECT):
            for placement in ('root', 'schema'):
                doc, body = self.body_document()
                doc['openapi'] = '3.0.3'
                if placement == 'root':
                    doc['jsonSchemaDialect'] = dialect
                else:
                    body['$schema'] = dialect
                self.refuse(doc)

    def test_supported_component_and_nested_dialects(self):
        doc, body = self.body_document()
        body.clear()
        body.update({'$schema': OAS_DIALECT, '$ref': '#/components/schemas/Value'})
        doc['components'] = {'schemas': {'Value': {
            '$schema': DIALECT, 'type': 'object', 'properties': {
                'value': {'$schema': OAS_DIALECT, 'type': 'integer'}},
            'required': ['value']}}}
        schema = run(doc)['operations'][0]['inputSchema']
        self.assertEqual(schema['properties']['body'], {'$ref': '#/$defs/s0'})
        self.assertEqual(schema['$defs']['s0']['properties']['value'], {'type': 'integer'})
        validator = jsonschema.Draft202012Validator(schema)
        self.assertEqual(list(validator.iter_errors({'path': {'item': 'x'}, 'body': {'value': 1}})), [])
        self.assertTrue(list(validator.iter_errors({'path': {'item': 'x'}, 'body': {'value': 'bad'}})))
        doc['components']['schemas']['Value']['properties']['value']['$schema'] = 'https://unknown.example.test'
        self.refuse(doc)

    def override_document(self, referenced=False):
        doc = document()
        common = {'name': 'filter', 'in': 'query', 'style': 'deepObject', 'explode': True,
                  'schema': {'type': 'object', 'properties': {'q': {'type': 'string'}}}}
        if referenced:
            doc['components'] = {'parameters': {'Filter': common}}
            common = {'$ref': '#/components/parameters/Filter'}
        doc['paths']['/items/{item}']['parameters'] = [common]
        operation(doc)['parameters'].append({'name': 'filter', 'in': 'query', 'schema': {'type': 'string', 'maxLength': 4}})
        return doc

    def test_overridden_unsupported_serializer_and_ref_are_inert(self):
        for referenced in (False, True):
            doc = self.override_document(referenced)
            op = run(doc)['operations'][0]
            self.assertEqual(op['inputSchema']['properties']['query']['properties']['filter'], {'type': 'string', 'maxLength': 4})
            p = next(p for p in op['serialization']['parameters'] if p['name'] == 'filter')
            self.assertEqual((p['style'], p['valueKind'], p['explode']), ('form', 'string', True))

    def test_unsupported_inherited_parameter_used_by_other_operation_refuses_all(self):
        doc = self.override_document()
        other = copy.deepcopy(operation(doc))
        other['operationId'] = 'update_item'
        other['parameters'] = other['parameters'][:1]
        doc['paths']['/items/{item}']['post'] = other
        self.refuse(doc)

    def test_duplicate_common_and_operation_identities_refuse_before_merge(self):
        for location in ('common', 'operation'):
            doc = self.override_document(True)
            if location == 'common':
                doc['paths']['/items/{item}']['parameters'] *= 2
            else:
                operation(doc)['parameters'].append(copy.deepcopy(operation(doc)['parameters'][-1]))
            self.refuse(doc)
        doc = self.override_document()
        doc['paths']['/items/{item}']['parameters'] = [
            {'in': 'header', 'name': 'X-Trace', 'schema': {'type': 'object'}},
            {'in': 'header', 'name': 'x-trace', 'schema': {'type': 'object'}}]
        operation(doc)['parameters'].append({'in': 'header', 'name': 'X-Trace', 'schema': {'type': 'string'}})
        self.refuse(doc)

    def test_overridden_unknown_schema_dialect_does_not_constrain_effective_parameter(self):
        doc = self.override_document()
        doc['paths']['/items/{item}']['parameters'][0]['schema']['$schema'] = 'https://unused.example.test/dialect'
        self.assertEqual(len(run(doc)['operations']), 1)

    def test_header_identity_resolved_before_effective_schema_validation(self):
        doc = document()
        doc['paths']['/items/{item}']['parameters'] = [{'in': 'header', 'name': 'X-Trace', 'schema': {'type': 'object'}}]
        operation(doc)['parameters'].append({'in': 'header', 'name': 'x-trace', 'schema': {'type': 'string'}})
        self.assertEqual(run(doc)['operations'][0]['inputSchema']['properties']['headers']['properties'], {'x-trace': {'type': 'string'}})

    def test_unresolved_identity_ref_cannot_be_bypassed(self):
        doc = self.override_document()
        doc['paths']['/items/{item}']['parameters'] = [{'$ref': '#/components/parameters/Missing'}]
        self.refuse(doc)


if __name__ == '__main__':
    unittest.main(verbosity=2)
