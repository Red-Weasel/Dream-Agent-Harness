"""Bounded, pure OpenAPI 3.0/3.1 -> Dream API catalog compiler (draft).

Behavioral reference: Rakazo installed-connectors.ts (Apache-2.0; see Dream
NOTICE). This independently implemented strict subset does not execute requests.
Compile errors are fixed messages, never provider text. See CONTRACT.md for the
supported subset and the runtime obligations which compilation cannot establish.
"""
from __future__ import annotations

import copy
import ipaddress
import json
import re
from urllib.parse import urlsplit, urlunsplit

from dream._mcp_wire_json import ProtocolLimitError, decode_json

MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_CATALOG_BYTES = 1024 * 1024
MAX_OPERATIONS = 100
MAX_SCHEMA_NODES = 20_000
MAX_EXPANDED_NODES = 50_000
MAX_COMPONENTS = 128
DIALECT = 'https://json-schema.org/draft/2020-12/schema'
OAS_DIALECT = 'https://spec.openapis.org/oas/3.1/dialect/base'
_SUPPORTED_DIALECTS = {DIALECT, OAS_DIALECT}
_METHODS = {'get', 'post', 'put', 'patch', 'delete'}
_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_.-]{0,119}\Z')
_ID = re.compile(r'[A-Za-z_][A-Za-z0-9_.-]{0,159}\Z')
_HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,120}\Z")
_SENSITIVE = re.compile(r'auth|cookie|credential|api[-_]?key|token|secret|password', re.I)
_TRANSPORT = {'host', 'connection', 'content-length', 'transfer-encoding', 'te',
              'trailer', 'upgrade', 'proxy-connection', 'proxy-authorization',
              'content-type', 'content-encoding', 'accept-encoding', 'expect',
              'forwarded', 'origin', 'referer'}
_SCALARS = {'string', 'integer', 'number', 'boolean'}
_SCHEMA_KEYS = {'$ref', '$schema', 'type', 'properties', 'required', 'additionalProperties',
                'items', 'allOf', 'anyOf', 'oneOf', 'not', 'enum', 'const',
                'minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum',
                'multipleOf', 'minLength', 'maxLength', 'minItems', 'maxItems',
                'uniqueItems', 'minProperties', 'maxProperties', 'title',
                'description', 'default', 'examples', 'example', 'deprecated',
                'readOnly', 'writeOnly', 'format', 'nullable'}


class OpenAPICompileError(ValueError):
    """Fixed public refusal with no imported text or credential values."""


def _fail():
    raise OpenAPICompileError('Unsupported or invalid OpenAPI document.')


def _object(value, allowed=None):
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value) or (allowed is not None and {key for key in value if not key.startswith('x-')} - allowed):
        _fail()
    return value


def _text(value, maximum=2000, empty=True):
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value):
        _fail()
    if any(ord(c) < 32 and c not in '\n\t' for c in value) or '\x7f' in value:
        _fail()
    return value


def _flag(obj, key, default=False):
    value = obj.get(key, default)
    if type(value) is not bool:
        _fail()
    return value


def _name(value):
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        _fail()
    return value


def _header(value, credential=False):
    if not isinstance(value, str) or not _HEADER.fullmatch(value):
        _fail()
    lower = value.lower()
    if lower in _TRANSPORT or lower.startswith(('proxy-', 'sec-', 'x-forwarded-')):
        _fail()
    if lower in {'cookie', 'set-cookie'} or (not credential and _SENSITIVE.search(value)):
        _fail()
    return lower


def _route(value, templates=True):
    _text(value, 2048, False)
    # Deliberately exclude encoded literals, query/fragment, dot segments and
    # alternate separators. Runtime must encode substitutions as single segments.
    if not value.startswith('/') or '//' in value or any(c in value for c in '%\\?#'):
        _fail()
    names = re.findall(r'\{([^{}]+)\}', value)
    rest = re.sub(r'\{[^{}]+\}', 'slot', value)
    if not re.fullmatch(r"/[A-Za-z0-9_./~!$&'()*+,;=:@-]*", rest):
        _fail()
    if any(p in {'.', '..'} for p in rest.split('/')) or (not templates and names):
        _fail()
    for name in names:
        _name(name)
    if len(names) != len(set(names)):
        _fail()
    return value, names


def _base(value):
    _text(value, 2048, False)
    if any(c.isspace() for c in value) or any(c in value for c in '\\%{}?#'):
        _fail()
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            _fail()
        host = parsed.hostname
        if ':' in host:
            host = '[' + ipaddress.IPv6Address(host).compressed + ']'
        else:
            if not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?', host) or '..' in host:
                _fail()
            host = host.lower()
        port = parsed.port
        if parsed.netloc.endswith(':') or port == 0:
            _fail()
        authority = host + (':' + str(port) if port and (parsed.scheme, port) not in {('https', 443), ('http', 80)} else '')
        path = parsed.path or '/'
        _route(path, templates=False)
        return urlunsplit((parsed.scheme, authority, path.rstrip('/'), '', ''))
    except (ValueError, UnicodeError):
        _fail()


def _auth(value):
    _object(value, {'type', 'name'})
    kind = value.get('type')
    if kind not in {'none', 'bearer', 'header', 'query'}:
        _fail()
    if kind in {'none', 'bearer'}:
        if set(value) != {'type'}:
            _fail()
        return {'type': kind}
    if set(value) != {'type', 'name'}:
        _fail()
    name = _header(value['name'], credential=True) if kind == 'header' else _name(value['name'])
    return {'type': kind, 'name': name}


class _Compiler:
    def __init__(self, doc, auth):
        self.doc = doc
        self.auth = auth
        self.v30 = doc['openapi'].startswith('3.0.')
        self.components = _object(doc.get('components', {}), {'schemas', 'parameters', 'requestBodies', 'securitySchemes', 'responses', 'headers', 'links', 'examples'})
        self.schemas = _object(self.components.get('schemas', {}))
        self.definitions = {}
        self.definition_names = {}
        self.unguarded = {}
        self.schema_nodes = 0
        self.expanded_nodes = 0
        self.catalog_bytes = 0
        self.metadata_nodes = 0
        for kind, values in self.components.items():
            if kind.startswith('x-'):
                continue
            _object(values)
            if len(values) > MAX_COMPONENTS:
                _fail()
            for key in values:
                _name(key)
        # Unused components confer no authority and need not fit the executable
        # subset. Resolve and validate only components reached by operations.
        self.schemes = self.components.get('securitySchemes', {})

    def scheme_descriptor(self, scheme):
        _object(scheme)
        if scheme.get('type') == 'http' and scheme.get('scheme') == 'bearer':
            _object(scheme, {'type', 'scheme', 'description', 'bearerFormat'})
            return {'type': 'bearer'}
        if scheme.get('type') == 'apiKey' and scheme.get('in') in {'header', 'query'}:
            _object(scheme, {'type', 'name', 'in', 'description'})
            return _auth({'type': scheme['in'], 'name': scheme.get('name')})
        return None

    def ref_name(self, value, kind):
        prefix = '#/components/' + kind + '/'
        if not isinstance(value, str) or not value.startswith(prefix):
            _fail()
        name = value[len(prefix):]
        _name(name)
        if name not in self.components.get(kind, {}):
            _fail()
        return name

    def resolve(self, value, kind):
        seen = set()
        for _ in range(32):
            _object(value)
            if '$ref' not in value:
                return value
            if {k for k in value if not k.startswith('x-')} != {'$ref'}:
                _fail()
            name = self.ref_name(value['$ref'], kind)
            if name in seen:
                _fail()
            seen.add(name)
            value = self.components[kind][name]
        _fail()

    def definition(self, name, depth):
        if name not in self.definition_names:
            if depth > 32:
                _fail()
            key = 's' + str(len(self.definition_names))
            self.definition_names[name] = key
            self.unguarded[name] = set()
            self.definitions[key] = self.schema(self.schemas[name], depth + 1, owner=name)
        return self.definition_names[name]

    def check_cycles(self):
        def visit(name, active, done):
            if name in active:
                _fail()
            if name in done:
                return
            active.add(name)
            for child in self.unguarded[name]:
                visit(child, active, done)
            active.remove(name)
            done.add(name)
        done = set()
        for name in self.unguarded:
            visit(name, set(), done)

    def schema(self, raw, depth=0, owner=None, guarded=False):
        self.schema_nodes += 1
        if self.schema_nodes > MAX_SCHEMA_NODES or depth > 32:
            _fail()
        if type(raw) is bool:
            if self.v30:
                _fail()
            return raw
        _object(raw, _SCHEMA_KEYS)
        if '$schema' in raw and (self.v30 or raw['$schema'] not in _SUPPORTED_DIALECTS):
            _fail()
        # Both supported source dialects share the retained validation subset.
        # The enclosing output schema declares Draft2020-12; no dialect fetch.
        if '$ref' in raw:
            if {k for k in raw if not k.startswith('x-') and k != '$schema'} != {'$ref'}:
                _fail()
            name = self.ref_name(raw['$ref'], 'schemas')
            if owner is not None and not guarded:
                self.unguarded[owner].add(name)
            return {'$ref': '#/$defs/' + self.definition(name, depth)}
        out = {}
        if 'type' in raw:
            typ = raw['type']
            allowed = _SCALARS | {'object', 'array'} | (set() if self.v30 else {'null'})
            if isinstance(typ, str):
                if typ not in allowed:
                    _fail()
            elif not self.v30 and isinstance(typ, list) and typ and all(isinstance(t, str) and t in allowed for t in typ) and len(typ) == len(set(typ)):
                pass
            else:
                _fail()
            out['type'] = typ
        for key in ('title', 'description', 'format'):
            if key in raw:
                _text(raw[key], 2000 if key == 'description' else 120)
                # Format is annotation-only; no runtime checker is promised.
                out[key] = raw[key]
        for key in ('deprecated', 'readOnly', 'writeOnly', 'uniqueItems'):
            if key in raw:
                out[key] = _flag(raw, key)
        # Request readOnly changes required/applicability semantics in OpenAPI;
        # refusing it avoids advertising writable server-owned fields.
        if raw.get('readOnly'):
            _fail()
        for key in ('default', 'examples', 'example', 'enum', 'const'):
            if key in raw:
                if key in {'examples', 'const'} and self.v30:
                    _fail()
                if key in {'enum', 'examples'} and (not isinstance(raw[key], list) or (key == 'enum' and not raw[key])):
                    _fail()
                if key == 'enum':
                    enc = [json.dumps(x, sort_keys=True, separators=(',', ':')) for x in raw[key]]
                    if len(set(enc)) != len(enc):
                        _fail()
                if key not in {'example', 'examples', 'default'}:
                    out[key] = raw[key]
                # Examples/defaults are intentionally excluded: runtime never
                # invents omitted inputs or publishes provider sample values.
        for key in ('minLength', 'maxLength', 'minItems', 'maxItems', 'minProperties', 'maxProperties'):
            if key in raw:
                if type(raw[key]) is not int or not 0 <= raw[key] <= 1_000_000:
                    _fail()
                out[key] = raw[key]
        for key in ('minimum', 'maximum', 'multipleOf'):
            if key in raw:
                if type(raw[key]) not in (int, float) or (key == 'multipleOf' and raw[key] <= 0):
                    _fail()
                out[key] = raw[key]
        for exclusive, inclusive in (('exclusiveMinimum', 'minimum'), ('exclusiveMaximum', 'maximum')):
            if exclusive in raw:
                if self.v30:
                    flag = _flag(raw, exclusive)
                    if flag:
                        if inclusive not in out:
                            _fail()
                        out[exclusive] = out.pop(inclusive)
                else:
                    if type(raw[exclusive]) not in (int, float):
                        _fail()
                    out[exclusive] = raw[exclusive]
        if 'properties' in raw:
            _object(raw['properties'])
            if len(raw['properties']) > 128:
                _fail()
            out['properties'] = {}
            for key, value in raw['properties'].items():
                _text(key, 120, False)
                out['properties'][key] = self.schema(value, depth + 1, owner, True)
        if 'required' in raw:
            req = raw['required']
            if not isinstance(req, list) or any(not isinstance(x, str) for x in req) or len(req) != len(set(req)):
                _fail()
            for key in req:
                _text(key, 120, False)
            out['required'] = req
        for key in ('items', 'additionalProperties', 'not'):
            if key in raw:
                if key == 'additionalProperties' and type(raw[key]) is bool:
                    out[key] = raw[key]
                else:
                    out[key] = self.schema(raw[key], depth + 1, owner, guarded or key != 'not')
        for key in ('allOf', 'anyOf', 'oneOf'):
            if key in raw:
                values = raw[key]
                if not isinstance(values, list) or not 1 <= len(values) <= 32:
                    _fail()
                out[key] = [self.schema(x, depth + 1, owner, guarded) for x in values]
        if 'nullable' in raw:
            if not self.v30:
                _fail()
            if _flag(raw, 'nullable'):
                # OAS3.0 nullable only changes an explicit type; enum/composition
                # may still exclude null, consistent with the specification.
                if not isinstance(out.get('type'), str):
                    _fail()
                out['type'] = [out['type'], 'null']
        return out

    def scalar_kind(self, schema):
        seen = set()
        while isinstance(schema, dict) and '$ref' in schema:
            key = schema['$ref'].split('/')[-1]
            if key in seen:
                _fail()
            seen.add(key)
            schema = self.definitions[key]
        if not isinstance(schema, dict):
            _fail()
        typ = schema.get('type')
        if not isinstance(typ, str):
            _fail()
        if typ in _SCALARS:
            return typ
        if typ == 'array' and self.scalar_kind(schema.get('items')) in _SCALARS:
            return 'array'
        _fail()

    def parameter(self, raw):
        raw = self.resolve(raw, 'parameters')
        _object(raw, {'name', 'in', 'description', 'required', 'deprecated', 'schema', 'style', 'explode', 'allowReserved', 'allowEmptyValue'})
        location = raw.get('in')
        if location not in {'path', 'query', 'header'}:
            _fail()
        name = _header(raw.get('name')) if location == 'header' else _name(raw.get('name'))
        if location == 'query' and _SENSITIVE.search(name):
            _fail()
        if self.auth['type'] == location and name == self.auth.get('name'):
            _fail()
        required = _flag(raw, 'required')
        if location == 'path' and not required:
            _fail()
        if 'description' in raw:
            _text(raw['description'])
        _flag(raw, 'deprecated')
        if _flag(raw, 'allowReserved') or _flag(raw, 'allowEmptyValue'):
            _fail()
        style = 'form' if location == 'query' else 'simple'
        explode = _flag(raw, 'explode', location == 'query')
        if raw.get('style', style) != style or (location == 'query' and not explode):
            _fail()
        schema = self.schema(raw.get('schema'))
        kind = self.scalar_kind(schema)
        if kind == 'array' and location != 'query':
            _fail()
        return {'name': name, 'in': location, 'required': required, 'schema': schema,
                'style': style, 'explode': explode, 'allowReserved': False,
                'valueKind': kind}

    def parameters(self, raw):
        # Resolve identities and detect duplicate declarations before merging.
        # Unsupported schemas/serializers in an overridden declaration are inert;
        # each operation compiles only its final effective parameter mapping.
        if not isinstance(raw, list) or len(raw) > 128:
            _fail()
        out = {}
        for item in raw:
            param = self.resolve(item, 'parameters')
            location = param.get('in')
            if location not in {'path', 'query', 'header', 'cookie'}:
                _fail()
            name = param.get('name')
            if location == 'header':
                if not isinstance(name, str) or not _HEADER.fullmatch(name):
                    _fail()
                name = name.lower()
            else:
                name = _name(name)
            key = (location, name)
            if key in out:
                _fail()
            out[key] = param
        return out

    def body(self, raw):
        raw = self.resolve(raw, 'requestBodies')
        _object(raw, {'required', 'description', 'content'})
        if 'description' in raw:
            _text(raw['description'])
        required = _flag(raw, 'required')
        content = _object(raw.get('content'), {'application/json'})
        if set(content) != {'application/json'}:
            _fail()
        media = _object(content['application/json'], {'schema'})
        return self.schema(media.get('schema')), required

    def security(self, raw):
        if not isinstance(raw, list) or len(raw) > 32:
            _fail()
        if not raw:
            return
        satisfied = False
        for alternative in raw:
            _object(alternative)
            if not alternative:
                satisfied = True  # Optional auth never prohibits owner auth.
                continue
            if len(alternative) != 1:
                _fail()  # Multiple simultaneous credentials are unsupported.
            name, scopes = next(iter(alternative.items()))
            if name not in self.schemes or not isinstance(scopes, list) or len(scopes) > 128 or any(not isinstance(x, str) for x in scopes):
                _fail()
            descriptor = self.scheme_descriptor(self.schemes[name])
            if not scopes and descriptor is not None and descriptor == self.auth:
                satisfied = True
        if not satisfied:
            _fail()

    def metadata(self, raw, schema=False):
        # Response metadata never produces actions or validation rules. Inspect
        # references without expanding them; sample/default values are literals.
        # Map keys (e.g. a property named "$ref") are not reference keywords.
        todo, seen = [(raw, schema, False)], set()
        schema_maps = {'properties', 'patternProperties', '$defs', 'definitions', 'dependentSchemas'}
        schema_values = {'items', 'additionalProperties', 'additionalItems', 'contains',
                         'propertyNames', 'not', 'if', 'then', 'else', 'unevaluatedProperties', 'unevaluatedItems'}
        schema_lists = {'allOf', 'oneOf', 'anyOf', 'prefixItems'}
        object_maps = {'headers', 'links', 'content', 'examples'}
        while todo:
            value, is_schema, is_map = todo.pop()
            self.metadata_nodes += 1
            if self.metadata_nodes > 100_000:
                _fail()
            if is_map:
                if isinstance(value, dict):
                    todo.extend((v, is_schema, False) for v in value.values())
                continue
            if isinstance(value, dict):
                if '$ref' in value:
                    ref = value['$ref']
                    if not isinstance(ref, str) or not ref.startswith('#/components/'):
                        _fail()
                    parts = ref[2:].split('/')
                    if len(parts) != 3 or parts[1] not in {'schemas', 'responses', 'headers', 'links', 'examples'}:
                        _fail()
                    name = self.ref_name(ref, parts[1])
                    if ref not in seen:
                        seen.add(ref)
                        todo.append((self.components[parts[1]][name], parts[1] == 'schemas', False))
                for key, child in value.items():
                    if key == '$ref' or key.startswith('x-'):
                        continue
                    if is_schema:
                        if key in schema_maps:
                            todo.append((child, True, True))
                        elif key in schema_values or key in schema_lists:
                            todo.append((child, True, False))
                    elif key == 'schema':
                        todo.append((child, True, False))
                    elif key in object_maps:
                        todo.append((child, False, True))
                    elif key not in {'example', 'examples', 'default', 'value', 'parameters', 'requestBody'}:
                        todo.append((child, False, False))
            elif isinstance(value, list):
                todo.extend((v, is_schema, False) for v in value)

    def responses(self, raw):
        _object(raw)
        if not raw or len(raw) > 32:
            _fail()
        for code, value in raw.items():
            if code.startswith('x-'):
                continue
            if code != 'default' and not re.fullmatch(r'[1-5](?:[0-9]{2}|XX)', code):
                _fail()
            _object(value)
            self.metadata(value)

    def expanded(self, value):
        todo = [(value, 0)]
        while todo:
            item, depth = todo.pop()
            self.expanded_nodes += 1
            if depth > 28 or self.expanded_nodes > MAX_EXPANDED_NODES:
                _fail()
            if isinstance(item, dict):
                todo.extend((v, depth + 1) for v in item.values())
            elif isinstance(item, list):
                todo.extend((v, depth + 1) for v in item)

    def attach_definitions(self, schema):
        needed = {}
        todo = [schema]
        while todo:
            item = todo.pop()
            if not isinstance(item, dict):
                continue
            if '$ref' in item:
                key = item['$ref'].split('/')[-1]
                if key not in needed:
                    needed[key] = self.definitions[key]
                    todo.append(needed[key])
            todo.extend(item.get('properties', {}).values())
            for key in ('items', 'additionalProperties', 'not'):
                if key in item:
                    todo.append(item[key])
            for key in ('allOf', 'anyOf', 'oneOf'):
                todo.extend(item.get(key, []))
        if needed:
            schema['$defs'] = needed
        self.expanded(schema)
        self.catalog_bytes += _json_size(schema)
        if self.catalog_bytes > MAX_CATALOG_BYTES:
            _fail()
        # Each operation is independently JSON-schema valid and caller-mutable.
        return copy.deepcopy(schema)

    def operation(self, method, path, slots, raw, common):
        _object(raw, {'operationId', 'description', 'summary', 'parameters', 'requestBody', 'responses', 'security', 'deprecated', 'tags'})
        ident = raw.get('operationId')
        if not isinstance(ident, str) or not _ID.fullmatch(ident):
            _fail()
        _flag(raw, 'deprecated')
        if 'tags' in raw:
            if not isinstance(raw['tags'], list) or len(raw['tags']) > 32:
                _fail()
            for tag in raw['tags']:
                _text(tag, 120, False)
        for key in ('description', 'summary'):
            if key in raw:
                _text(raw[key])
        self.security(raw.get('security', self.doc.get('security', [])))
        self.responses(raw.get('responses'))
        params = dict(common)
        params.update(self.parameters(raw.get('parameters', [])))
        params = {key: self.parameter(value) for key, value in params.items()}
        if set(slots) != {name for location, name in params if location == 'path'}:
            _fail()
        schema = {'$schema': DIALECT, 'type': 'object', 'properties': {}, 'additionalProperties': False}
        outer_required = []
        metadata = []
        for location, group in (('path', 'path'), ('query', 'query'), ('header', 'headers')):
            selected = [p for (loc, _), p in params.items() if loc == location]
            if not selected:
                continue
            group_schema = {'type': 'object', 'properties': {p['name']: p['schema'] for p in selected}, 'additionalProperties': False}
            required = [p['name'] for p in selected if p['required']]
            if required:
                group_schema['required'] = required
                outer_required.append(group)
            schema['properties'][group] = group_schema
            metadata.extend({k: v for k, v in p.items() if k != 'schema'} | {'group': group} for p in selected)
        body = None
        if 'requestBody' in raw:
            if method == 'get':
                _fail()
            body_schema, required = self.body(raw['requestBody'])
            schema['properties']['body'] = body_schema
            if required:
                outer_required.append('body')
            body = {'group': 'body', 'mediaType': 'application/json', 'required': required}
        if outer_required:
            schema['required'] = outer_required
        return {'id': ident, 'method': method.upper(), 'path': path,
                'description': raw.get('description', raw.get('summary', method.upper() + ' ' + path)),
                'readOnly': method == 'get', 'inputSchema': self.attach_definitions(schema),
                'serialization': {'parameters': metadata, 'body': body,
                                  'pathEncoding': 'rfc3986-single-segment',
                                  'queryEncoding': 'form-utf8',
                                  'headerEncoding': 'ascii-no-controls'}}

    def compile(self):
        # Only effective operation requirements constrain selected owner auth.
        paths = _object(self.doc.get('paths'))
        if not paths or len(paths) > 100:
            _fail()
        operations, ids, shapes = [], set(), set()
        for path, item in paths.items():
            path, slots = _route(path)
            shape = re.sub(r'\{[^{}]+\}', '{}', path)
            if shape in shapes:
                _fail()
            shapes.add(shape)
            _object(item, _METHODS | {'parameters', 'summary', 'description'})
            for key in ('summary', 'description'):
                if key in item:
                    _text(item[key])
            common = self.parameters(item.get('parameters', []))
            if not _METHODS & item.keys():
                _fail()
            for method in sorted(_METHODS & item.keys()):
                if len(operations) >= MAX_OPERATIONS:
                    _fail()
                operation = self.operation(method, path, slots, item[method], common)
                if operation['id'].casefold() in ids:
                    _fail()
                ids.add(operation['id'].casefold())
                operations.append(operation)
        self.check_cycles()
        return operations


def _json_size(value):
    size = 0
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    for chunk in encoder.iterencode(value):
        size += len(chunk.encode('utf-8'))
        if size > MAX_CATALOG_BYTES:
            _fail()
    return size


def compile_document(raw_bytes: bytes, approved_base: str, auth_descriptor: dict) -> dict:
    """Compile bounded bytes, an already approved URL, and public auth metadata.

    Deterministic and atomic: returns the entire catalog or one sanitized error.
    URL canonicalization is syntactic, NOT DNS/SSRF approval or authorization.
    Caller must validate schemas in Dream's isolated worker before publication.
    """
    try:
        if type(raw_bytes) is not bytes:
            _fail()
        doc = decode_json(raw_bytes, limit=MAX_DOCUMENT_BYTES)
        _object(doc, {'openapi', 'info', 'servers', 'paths', 'components', 'security', 'jsonSchemaDialect', 'tags', 'externalDocs'})
        version = doc.get('openapi')
        if not isinstance(version, str) or not re.fullmatch(r'3\.[01]\.[0-9]{1,3}', version):
            _fail()
        if 'jsonSchemaDialect' in doc and (version.startswith('3.0.') or doc['jsonSchemaDialect'] not in _SUPPORTED_DIALECTS):
            _fail()
        info = _object(doc.get('info'), {'title', 'version', 'description', 'contact', 'license', 'termsOfService'})
        _text(info.get('title'), 200, False)
        _text(info.get('version'), 120, False)
        if 'description' in info:
            _text(info['description'])
        base = _base(approved_base)
        servers = doc.get('servers')
        if not isinstance(servers, list) or not 1 <= len(servers) <= 8:
            _fail()
        for index, server in enumerate(servers):
            _object(server, {'url', 'description'})
            if 'description' in server:
                _text(server['description'])
            candidate = _base(server.get('url'))
            # Only the first server contributes a target.
            if index == 0 and candidate != base:
                _fail()
        auth = _auth(auth_descriptor)
        compiler = _Compiler(doc, auth)
        catalog = {'catalogVersion': 1, 'kind': 'openapi', 'openapiVersion': version,
                   'baseUrl': base, 'auth': auth, 'operations': compiler.compile()}
        _json_size(catalog)
        return catalog
    except (ProtocolLimitError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        raise OpenAPICompileError('Unsupported or invalid OpenAPI document.') from None
