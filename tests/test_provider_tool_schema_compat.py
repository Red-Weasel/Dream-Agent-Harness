"""Real bundled catalogs at the HTTP boundary, without accounts or model calls."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from jsonschema import Draft202012Validator

from dream.core.backends.openai_compat import _tool_schema
from dream.core.backends.transports import base
from dream.core.backends.transports.anthropic import AnthropicMessagesTransport
from dream.core.backends.transports.responses import OpenAIResponsesTransport
from dream.tools.native import NATIVE_TOOLS
from dream.tools.registry import _BASE_TOOLS
from dream.tools import bot_tools, installed_skill_tools, media_tools, notes, vision, web, widgets

FIXTURES = Path(__file__).parent / 'transport_fixtures'


def catalog(which):
    if which == 'registry':
        tools = [*NATIVE_TOOLS, *_BASE_TOOLS]
    else:
        # Bundled multimodal bot catalog from start_bot_engine; no selected MCP apps.
        tools = [*NATIVE_TOOLS, *bot_tools.BOT_TOOLS, notes.note, notes.read_notes,
                 web.web_search, web.browse, widgets.ask_user_input,
                 installed_skill_tools.skill_find, installed_skill_tools.skill_open,
                 installed_skill_tools.skill_file,
                 *[t for t in media_tools.MEDIA_TOOLS if t.name == 'media_read'], vision.view_image]
    return [_tool_schema(t) for t in tools]


class FixtureCredentials:
    async def current(self):
        return SimpleNamespace(access='fixture-oauth', refresh=None)

    async def bearer(self):
        return 'fixture-oauth'


def transport(provider, *, oauth=False):
    credentials = FixtureCredentials() if oauth else None
    if provider == 'anthropic':
        return AnthropicMessagesTransport(credentials=credentials, api_key='fixture-key', timeout=httpx.Timeout(2))
    return OpenAIResponsesTransport(credentials=credentials, api_key='fixture-key', base_url='https://fixture.invalid/v1',
        session_id='fixture', model_card={}, provider_key=provider, timeout=httpx.Timeout(2))


def payload(tools):
    return {'model': 'fixture', 'messages': [{'role': 'user', 'content': 'you there?'}], 'tools': tools}


@pytest.mark.parametrize('provider', ['anthropic', 'xai'])
@pytest.mark.parametrize('which', ['registry', 'bots'])
@pytest.mark.parametrize('oauth', [True, False])
async def test_real_catalog_passes_reported_wire_schema_gate(provider, which, oauth, monkeypatch):
    tools = catalog(which)
    original = deepcopy(tools)
    captures = []

    def receive(request):
        body = json.loads(request.content)
        if oauth:
            assert request.headers['authorization'] == 'Bearer fixture-oauth'
            assert 'x-api-key' not in request.headers
        captures.append(body)
        for tool in body['tools']:
            schema = tool['input_schema' if provider == 'anthropic' else 'parameters']
            unsupported = (any(key in schema for key in ('oneOf', 'anyOf', 'allOf'))
                           if provider == 'anthropic' else any(
                               branch.get('type') != 'object'
                               for key in ('oneOf', 'anyOf') for branch in schema.get(key, [])))
            if unsupported:
                return httpx.Response(400, json={'error': {'message': f"{tool['name']}: root combinator rejected"}})
            assert schema['type'] == 'object'
            Draft202012Validator.check_schema(schema)
        fixture = 'anthropic_text.sse' if provider == 'anthropic' else 'responses_text.sse'
        return httpx.Response(200, text=(FIXTURES / fixture).read_text())

    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(receive))
    wire = transport(provider, oauth=oauth)
    try:
        result = await wire.post(payload(tools))
        assert result.status_code == 200, result.text
        assert result.json()['choices'][0]['message']['content']
        assert len(captures) == 1
        assert len(captures[0]['tools']) == len(tools)
        repeated = await wire.post(payload(tools))
        assert repeated.status_code == 200
        assert captures[1] == captures[0]
        assert tools == original
    finally:
        await wire.aclose()


@pytest.mark.parametrize('provider', ['anthropic', 'xai'])
@pytest.mark.parametrize('which', ['registry', 'bots'])
def test_projection_retains_properties_constraints_and_canonical_catalog(provider, which):
    tools = catalog(which)
    original = deepcopy(tools)
    body = transport(provider).build(payload(tools))
    key = 'input_schema' if provider == 'anthropic' else 'parameters'
    for canonical, advertised in zip(tools, body['tools']):
        source = canonical['function']['parameters']
        target = advertised[key]
        if any(k in source for k in ('oneOf', 'anyOf', 'allOf')):
            assert target['properties'] == source['properties']
            assert target['required'] == sorted(source['required'])
            assert 'Dream validates them before execution' in target['description']
            encoded = target['description'].split('execution): ', 1)[1]
            assert json.loads(encoded) == {k: source[k] for k in ('oneOf', 'anyOf', 'allOf') if k in source}
        else:
            assert target == source
        target['properties']['__fixture_mutation'] = {'type': 'string'}
    assert tools == original


@pytest.mark.parametrize('which', ['registry', 'bots'])
def test_working_codex_and_gemini_catalog_mappings_stay_unchanged(which):
    from dream.core.backends.transports.codex import CodexResponsesTransport
    from dream.core.backends.transports.gemini import GeminiTransport
    tools = catalog(which)
    original = deepcopy(tools)
    codex = CodexResponsesTransport(credentials=None, session_id='fixture', model_card={})
    gemini = GeminiTransport(api_key='fixture', base_url='https://fixture.invalid', timeout=httpx.Timeout(2))
    codex_tools = codex.build(payload(tools))['tools']
    gemini_tools = gemini.build(payload(tools))['tools'][0]['functionDeclarations']
    assert [t['parameters'] for t in codex_tools] == [t['function']['parameters'] for t in original]
    assert [t['parametersJsonSchema'] for t in gemini_tools] == [t['function']['parameters'] for t in original]
    assert tools == original


@pytest.mark.parametrize('provider', ['anthropic', 'xai'])
@pytest.mark.parametrize('fields', [
    {'old_string': 'alpha', 'new_string': 'beta', 'edits': [{'old_string': 'alpha', 'new_string': 'beta'}]},
    {'old_string': None, 'new_string': 'beta'},
    {'old_string': 123, 'new_string': 'beta'},
    {'old_string': 'alpha', 'new_string': None},
    {'edits': []},
    {'edits': [{'old_string': None, 'new_string': 'beta'}]},
    {'edits': [{'old_string': 'alpha', 'new_string': 12}]},
])
async def test_projected_request_never_weakens_execution_validation(provider, fields, tmp_path, monkeypatch):
    from dream.tools.files import str_replace_edit
    from test_description_discovery_http import _backend
    path = tmp_path / 'edit.txt'
    path.write_text('alpha\n')
    calls = []

    async def handler(args):
        calls.append('handler')
        raise AssertionError('Malformed edit reached handler')

    async def permission(name, args):
        calls.append('permission')
        return True

    monkeypatch.setattr(str_replace_edit, 'handler', handler)
    backend = _backend([str_replace_edit], mode='default')
    backend.permission_cb = permission
    source = deepcopy(backend._request_tools())
    transport(provider).build(payload(backend._request_tools()))
    text, failed = await backend._exec_tool('str_replace_edit', {'path': str(path), **fields})
    assert failed and 'Nothing ran' in text
    assert calls == []
    assert path.read_text() == 'alpha\n'
    assert backend._request_tools() == source


def test_branch_properties_required_and_nested_schema_are_retained():
    from dream.core.backends.transports.tool_schema import object_tool_schema
    nested = {'anyOf': [{'type': 'string'}, {'type': 'null'}]}
    source = {'type': 'object', 'properties': {'shared': nested}, 'required': ['shared'],
              'anyOf': [
                  {'type': 'object', 'properties': {'a': {'type': 'string'}, 'mode': {'const': 'a'}}, 'required': ['a', 'mode']},
                  {'type': 'object', 'properties': {'b': {'type': 'integer'}, 'mode': {'const': 'b'}}, 'required': ['b', 'mode']},
              ]}
    before = deepcopy(source)
    actual = object_tool_schema(source, name='fixture')
    assert set(actual['properties']) == {'a', 'b', 'shared', 'mode'}
    assert actual['properties']['mode'] == {'anyOf': [{'const': 'a'}, {'const': 'b'}]}
    assert actual['required'] == ['mode', 'shared']
    assert actual['properties']['shared'] == nested
    for args in [{'shared': None, 'a': 'text', 'mode': 'a'}, {'shared': 'x', 'b': 3, 'mode': 'b'}]:
        assert Draft202012Validator(source).is_valid(args)
        assert Draft202012Validator(actual).is_valid(args)
    assert source == before


def test_root_allof_requires_every_branch_and_compositions_remain_guidance():
    from dream.core.backends.transports.tool_schema import object_tool_schema
    schema = {'type': 'object', 'allOf': [
        {'properties': {'a': {'type': 'string'}}, 'required': ['a']},
        {'properties': {'b': {'type': 'integer'}}, 'required': ['b']}]}
    result = object_tool_schema(schema, name='fixture')
    assert result['required'] == ['a', 'b']
    assert set(result['properties']) == {'a', 'b'}
    assert not Draft202012Validator(result).is_valid({'a': 'x'})
    assert Draft202012Validator(result).is_valid({'a': 'x', 'b': 2})


@pytest.mark.parametrize('schema', [
    {'type': 'object', 'oneOf': [{'type': 'string'}, {'type': 'object'}]},
    {'type': 'object', 'anyOf': [{'$ref': '#/$defs/variant'}]},
    {'type': 'object', 'allOf': []},
    {'type': 'object', 'oneOf': [
        {'$defs': {'value': {'type': 'string'}}, 'properties': {'a': {'$ref': '#/$defs/value'}}}]},
    {'type': 'object', 'anyOf': [
        {'if': {'required': ['a']}, 'then': {'properties': {'b': {'type': 'string'}}}}]},
    {'type': 'object', 'allOf': [False]},
    {'type': 'object', 'allOf': [
        {'properties': {'a': {'type': 'string'}}}, {'properties': {'a': {'type': 'integer'}}}]},
])
@pytest.mark.parametrize('provider', ['anthropic', 'xai'])
async def test_unprojectable_schema_fails_before_http_without_hidden_tool_drop(schema, provider, monkeypatch):
    def no_http(request):
        raise AssertionError('Unprojectable schema reached HTTP')
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(no_http))
    tool = {'type': 'function', 'function': {'name': 'fixture_bad_schema', 'parameters': schema}}
    wire = transport(provider)
    try:
        with pytest.raises(ValueError, match='fixture_bad_schema'):
            await wire.post(payload([tool]))
    finally:
        await wire.aclose()


@pytest.mark.parametrize('provider', ['anthropic', 'xai'])
@pytest.mark.parametrize('allowed', [True, False])
@pytest.mark.parametrize('fields', [
    {'old_string': 'alpha', 'new_string': 'beta'},
    {'edits': [{'old_string': 'alpha', 'new_string': 'beta'}]},
])
async def test_valid_projected_edits_keep_permission_boundary(provider, allowed, fields, tmp_path):
    from dream.tools.files import str_replace_edit
    from dream.tools.context import ToolContext, set_context
    from test_description_discovery_http import _backend
    set_context(ToolContext(store=None, working=None, browser=None,
                           session_id='wire-edit-contract', workspace=tmp_path))
    path = tmp_path / 'edit.txt'
    path.write_text('alpha\n')
    calls = []

    async def permission(name, args):
        calls.append(name)
        return allowed

    backend = _backend([str_replace_edit], mode='default')
    backend.permission_cb = permission
    transport(provider).build(payload(backend._request_tools()))
    text, failed = await backend._exec_tool('str_replace_edit', {'path': str(path), **fields})
    assert failed is not allowed, text
    assert calls == ['str_replace_edit']
    assert path.read_text() == ('beta\n' if allowed else 'alpha\n')


@pytest.mark.parametrize('extra, expected', [(True, {}), ({'type': 'number'}, {'anyOf': [{'type': 'string'}, {'type': 'number'}]}), (False, {'type': 'string'})])
def test_alternative_does_not_narrow_another_branches_extra_property(extra, expected):
    from dream.core.backends.transports.tool_schema import object_tool_schema
    source = {'type': 'object', 'anyOf': [
        {'properties': {'value': {'type': 'string'}, 'a': {'const': True}}, 'required': ['a']},
        {'properties': {'b': {'const': True}}, 'required': ['b'], 'additionalProperties': extra},
    ]}
    projected = object_tool_schema(source, name='fixture')
    assert projected['properties']['value'] == expected
    for args in [{'a': True, 'value': 'text'}, {'b': True, 'value': 7}, {'b': True, 'value': None}]:
        if Draft202012Validator(source).is_valid(args):
            assert Draft202012Validator(projected).is_valid(args), args


def test_root_property_constraints_still_apply_to_every_branch():
    from dream.core.backends.transports.tool_schema import object_tool_schema
    source = {'type': 'object', 'properties': {'value': {'type': 'string'}},
              'anyOf': [{'required': ['value']}, {'properties': {'b': {'type': 'number'}}}]}
    projected = object_tool_schema(source, name='fixture')
    assert projected['properties']['value'] == {'type': 'string'}
    assert not Draft202012Validator(projected).is_valid({'b': 2, 'value': None})
