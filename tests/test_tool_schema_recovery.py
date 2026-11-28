"""DREAM-325: replay invalid tool calls without a model or private task text."""
import json

import pytest

from dream.core import discovery
from dream.core.backends.openai_compat import _tool_schema
from dream.tools.context import ToolContext, set_context
from dream.tools.project import update_plan, _LAST_PLAN
from test_description_discovery_http import _backend, _tool


@pytest.mark.asyncio
@pytest.mark.parametrize('args', [
    # A structural miss (wrong top-level key, no `phases`) still fails schema validation and returns the canonical
    # contract. A phases-present-but-nameless phase now reaches the handler's targeted error instead (DREAM-467),
    # covered by test_update_plan_forgiving_467::test_a_phase_without_a_name_is_still_a_clear_error.
    {'plan': [{'title': 'Inspect', 'status': 'in_progress'}]},
])
async def test_plan_schema_failure_supplies_complete_contract_without_running(tmp_path, args):
    set_context(ToolContext(store=None, working=None, browser=None,
                           session_id='schema-test', workspace=tmp_path))
    _LAST_PLAN.clear()
    b = _backend([update_plan], mode='descriptions')
    original_tools = b._request_tools()
    text, failed = await b._exec_tool('update_plan', args)
    assert failed and 'Nothing ran' in text
    assert not (tmp_path / 'PLAN.md').exists()
    recovered = json.loads(text.split('Canonical parameters JSON:\n', 1)[1])
    assert recovered == _tool_schema(update_plan)['function']['parameters']
    # DREAM-467: phases/steps accept an object OR a plain string (the handler normalizes); the recovery
    # contract shows that permissive shape.
    assert recovered['properties']['phases']['items']['type'] == ['object', 'string']
    assert b._request_tools() == original_tools, 'repair must not mutate the cached tools array'
    # The model must explicitly issue the corrected call. No guessed aliases or auto retry.
    result, failed = await b._exec_tool('tool_call', {
        'name': 'update_plan', 'arguments': {'phases': [{'name': 'Inspect', 'status': 'in_progress'}]}})
    assert not failed and 'PLAN.md updated' in result
    assert (tmp_path / 'PLAN.md').exists()


@pytest.mark.asyncio
async def test_wrapped_lookup_now_runs_and_direct_lookup_works():
    # DREAM-469: wrapping the lookup control -- tool_call(name='tool_schema', ...) -- was the single most common
    # live tool_call failure. It now RUNS the lookup instead of refusing. A direct tool_schema call still works,
    # and the invoker itself stays refused through the wrapper (no routing a call through the wrapper twice).
    b = _backend([update_plan], mode='descriptions')
    wrapped, failed = await b._exec_tool('tool_call', {
        'name': 'tool_schema', 'arguments': {'name': 'update_plan'}})
    assert not failed and '"phases"' in wrapped and '"name"' in wrapped
    definition, failed = await b._exec_tool('tool_schema', {'name': 'update_plan'})
    assert not failed and '"phases"' in definition and '"name"' in definition
    refused, failed = await b._exec_tool('tool_call', {'name': 'tool_call', 'arguments': {}})
    assert failed and 'Nothing ran' in refused
    lookup, invoke = b._request_tools()[:2]
    assert 'Call tool_schema directly' in lookup['function']['description']


@pytest.mark.asyncio
async def test_recovery_never_echoes_supplied_values_or_runs_permission():
    calls = []
    tool = _tool('test_write', calls, required=('path',))
    b = _backend([tool], mode='descriptions')
    async def permission(*args):
        raise AssertionError('Invalid arguments must stop before permission')
    b.permission_cb = permission
    text, failed = await b._exec_tool('tool_call', {'name': tool.name, 'arguments': {'path': {'secret': 'private'}}})
    assert failed and 'Canonical parameters JSON' in text
    assert 'secret' not in text and 'private' not in text and not calls


@pytest.mark.asyncio
async def test_large_schema_is_not_truncated_into_invalid_json():
    tool = _tool('large', [], required=('path',))
    tool.input_schema['properties']['path']['description'] = 'x' * 20000
    b = _backend([tool], mode='descriptions')
    text, failed = await b._exec_tool('large', {})
    assert failed and len(text) < 700
    assert 'tool_schema' in text and 'directly' in text
    assert 'Canonical parameters JSON' not in text


@pytest.mark.asyncio
async def test_scope_refusal_does_not_leak_definition():
    b = _backend([update_plan], mode='descriptions')
    text, failed = await b._exec_tool('update_plan', {}, allowed={'read_file'})
    assert failed and 'not available' in text
    assert 'phases' not in text and 'Canonical parameters' not in text


def test_plan_catalog_names_actual_required_fields_before_first_use():
    line = discovery.catalog_line(_tool_schema(update_plan))
    assert 'phases' in line and 'name' in line and 'status' in line
    assert 'pending' in line and 'in_progress' in line and 'done' in line


@pytest.mark.asyncio
async def test_external_schema_stays_out_of_recovery_and_uses_bounded_lookup_hint(monkeypatch):
    from dream.core import tool_validation
    tool = _tool('external_lookup', [], required=('path',))
    tool.input_schema['description'] = 'external-source-marker' * 10000
    tool_validation.mark_external_tool(tool)
    async def refused(schema, args):
        return 'Invalid tool arguments at arguments: missing required field path. Nothing ran.'
    monkeypatch.setattr(tool_validation, 'validate_external', refused)
    b = _backend([tool], mode='descriptions')
    text, failed = await b._exec_tool(tool.name, {})
    assert failed and len(text) < 700 and 'external-source-marker' not in text
    assert 'Canonical parameters JSON' not in text
    assert 'tool_schema directly' in text


@pytest.mark.asyncio
async def test_scoped_large_schema_does_not_recommend_unavailable_lookup():
    tool = _tool('scoped_large', [], required=('path',))
    tool.input_schema['properties']['path']['description'] = 'x' * 20000
    b = _backend([tool], mode='descriptions')
    text, failed = await b._exec_tool(tool.name, {}, allowed={tool.name})
    assert failed and 'offered tool definition' in text
    assert 'tool_schema' not in text
