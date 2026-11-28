"""Replay October 17 edit argument failures before permission or file effects."""
import json

import pytest

from dream.core.backends.openai_compat import _tool_schema
from dream.tools.context import ToolContext, set_context
from dream.tools.files import str_replace_edit
from test_description_discovery_http import _backend


@pytest.mark.asyncio
@pytest.mark.parametrize('fields', [
    {'replacements': [{'old': 'alpha', 'new': 'beta'}]},
    {'context': 'alpha', 'replacement': 'beta'},
    {'old_string': 'alpha'},
    {'new_string': 'beta'},
    {'edits': []},
    {'edits': [{'old_string': 'alpha'}]},
    {'old_string': 'alpha', 'new_string': 'beta',
     'edits': [{'old_string': 'alpha', 'new_string': 'beta'}]},
    {'old_string': 'alpha', 'edits': [{'old_string': 'alpha', 'new_string': 'beta'}]},
])
async def test_invalid_edit_shape_returns_contract_before_permission_or_handler(tmp_path, monkeypatch, fields):
    path = tmp_path / 'fixture.txt'
    path.write_text('alpha\n')
    calls = []

    async def handler(args):
        calls.append('handler')
        raise AssertionError('invalid edit reached handler')

    async def permission(name, args):
        calls.append('permission')
        return True

    monkeypatch.setattr(str_replace_edit, 'handler', handler)
    backend = _backend([str_replace_edit], mode='descriptions')
    backend.permission_cb = permission
    original_tools = backend._request_tools()
    text, failed = await backend._exec_tool('tool_call', {
        'name': 'str_replace_edit', 'arguments': {'path': str(path), **fields}})
    assert failed and 'Nothing ran' in text
    assert calls == []
    schema = json.loads(text.split('Canonical parameters JSON:\n', 1)[1])
    assert schema == _tool_schema(str_replace_edit)['function']['parameters']
    assert len(text.encode()) < 4096
    assert path.read_text() == 'alpha\n'
    assert backend._request_tools() == original_tools


@pytest.mark.asyncio
@pytest.mark.parametrize('fields', [
    {'old_string': 'alpha', 'new_string': 'beta'},
    {'edits': [{'old_string': 'alpha', 'new_string': 'beta'}]},
])
async def test_valid_single_and_batch_edits_run_once_after_permission(tmp_path, fields):
    set_context(ToolContext(store=None, working=None, browser=None,
                           session_id='edit-contract', workspace=tmp_path))
    path = tmp_path / 'fixture.txt'
    path.write_text('alpha\n')
    calls = []

    async def permission(name, args):
        calls.append(name)
        return True

    backend = _backend([str_replace_edit], mode='descriptions')
    backend.permission_cb = permission
    text, failed = await backend._exec_tool('tool_call', {
        'name': 'str_replace_edit', 'arguments': {'path': 'fixture.txt', **fields}})
    assert not failed, text
    assert calls == ['str_replace_edit']
    assert path.read_text() == 'beta\n'
