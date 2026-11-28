"""Model-facing Craft operations stay session/workspace bound and policy gated."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dream.core import policy
from dream.tools import craft_tools


class Pool:
    def __init__(self, workspace):
        self.workspace = workspace
        self.calls = []

    async def discover(self, app):
        self.calls.append(('discover', app))
        return [{'name': 'document.inspect', 'input_schema': {'type': 'object'}}]

    async def call(self, app, name, arguments):
        self.calls.append(('call', app, name, arguments))
        return {'content': [{'type': 'text', 'text': 'observed'}], 'is_error': False}

    async def close(self, app=None):
        self.calls.append(('close', app))
        return {'closed': [app] if app else ['photocraft']}


@pytest.fixture
def context(tmp_path, monkeypatch):
    state = SimpleNamespace(workspace=tmp_path, craft_apps=None)
    monkeypatch.setattr(craft_tools, 'ctx', lambda: state)
    monkeypatch.setattr(craft_tools, 'CraftApps', Pool)
    return state


async def test_discovery_and_calls_share_only_this_session_native_state(context):
    result = await craft_tools.craft_tools.handler({'app': 'photocraft'})
    assert not result.get('is_error')
    first = context.craft_apps
    assert first.calls == [('discover', 'photocraft')]
    result = await craft_tools.craft_call.handler({'app': 'photocraft', 'tool': 'document.inspect', 'arguments': {}})
    assert result['content'][0]['text'] == 'observed'
    assert first.calls[-1] == ('call', 'photocraft', 'document.inspect', {})
    await craft_tools.craft_close.handler({'app': 'photocraft'})
    assert first.calls[-1] == ('close', 'photocraft')
    await craft_tools.craft_close.handler({})
    assert context.craft_apps is None


async def test_catalog_and_empty_close_never_create_native_sessions(context, monkeypatch):
    async def catalog():
        return [{'app': 'photocraft', 'installed_version': '0.14.0', 'status': 'ready_for_discovery'}]
    monkeypatch.setattr(craft_tools, 'app_catalog', catalog)
    result = await craft_tools.craft_apps.handler({})
    assert json.loads(result['content'][0]['text'])['apps'][0]['app'] == 'photocraft'
    assert context.craft_apps is None
    await craft_tools.craft_close.handler({})
    assert context.craft_apps is None


async def test_tool_discovery_pages_metadata_then_returns_one_exact_schema(context, monkeypatch):
    async def many(self, app):
        return [{'name': f'tool-{i}', 'description': 'Observed operation', 'input_schema': {'type': 'object'}} for i in range(55)]
    monkeypatch.setattr(Pool, 'discover', many)
    result = await craft_tools.craft_tools.handler({'app': 'photocraft', 'offset': 20})
    data = json.loads(result['content'][0]['text'])
    assert data['total_tools'] == 55 and len(data['tools']) == 20 and data['next_offset'] == 40
    assert data['tools'][0]['name'] == 'tool-20' and 'input_schema' not in data['tools'][0]
    result = await craft_tools.craft_tools.handler({'app': 'photocraft', 'tool': 'tool-51'})
    data = json.loads(result['content'][0]['text'])
    assert data['tools'] == [{'name': 'tool-51', 'description': 'Observed operation', 'input_schema': {'type': 'object'}}]


async def test_asset_subdirectory_is_scoped_and_needs_explicit_close_to_switch(context):
    assets = context.workspace / 'assets'
    assets.mkdir()
    result = await craft_tools.craft_tools.handler({'app': 'photocraft', 'directory': 'assets'})
    assert not result.get('is_error') and context.craft_apps.workspace == assets
    await craft_tools.craft_call.handler({'app': 'photocraft', 'tool': 'inspect', 'arguments': {}})
    assert context.craft_apps.calls[-1][0] == 'call'
    for directory in ('../outside', '/tmp', '.', '.git', 'missing'):
        result = await craft_tools.craft_tools.handler({'app': 'photocraft', 'directory': directory})
        assert result.get('is_error')
    await craft_tools.craft_close.handler({})
    result = await craft_tools.craft_tools.handler({'app': 'photocraft'})
    assert not result.get('is_error') and context.craft_apps.workspace == context.workspace


async def test_call_without_discovery_does_not_launch_and_workspace_switch_refuses(context):
    result = await craft_tools.craft_call.handler({'app': 'photocraft', 'tool': 'save', 'arguments': {}})
    assert result.get('is_error') and context.craft_apps is None
    await craft_tools.craft_tools.handler({'app': 'photocraft'})
    old = context.craft_apps
    other = context.workspace / 'other'
    other.mkdir()
    context.workspace = other
    result = await craft_tools.craft_call.handler({'app': 'photocraft', 'tool': 'save', 'arguments': {}})
    assert result.get('is_error')
    assert not any(call[0] == 'call' for call in old.calls)
    await craft_tools.craft_close.handler({})
    await craft_tools.craft_tools.handler({'app': 'photocraft'})
    assert context.craft_apps.workspace == other


@pytest.mark.parametrize('mode', ['plan', 'ask', 'accept-edits', 'auto'])
def test_metadata_is_readonly_but_native_actions_retain_mode_policy(tmp_path, mode):
    assert policy.decide('craft_apps', {}, mode, tmp_path)[0] == 'allow'
    for name in ('craft_tools', 'craft_call', 'craft_close'):
        expected = 'deny' if mode == 'plan' else 'allow' if mode == 'auto' else 'ask'
        assert policy.decide(name, {'app': 'photocraft'}, mode, tmp_path)[0] == expected
        assert policy.decide('mcp__foreign__' + name, {}, 'auto', tmp_path)[0] == 'ask'


def test_declared_custom_name_cannot_borrow_native_auto_permission(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, '_CUSTOM_NAMES', {'craft_call'})
    assert policy.decide('craft_call', {}, 'auto', tmp_path)[0] == 'ask'


async def test_engine_cleanup_closes_only_its_own_craft_pool(tmp_path):
    from dream.core.engine import Engine
    own, unrelated = Pool(tmp_path), Pool(tmp_path)
    engine = Engine.__new__(Engine)
    engine.bot = object()  # Skip owner session hooks in this isolated lifecycle fixture.
    engine.backend = None
    engine.store = None
    engine._tool_context = SimpleNamespace(craft_apps=own, computer=None)
    engine._deregister_persistent_mcp = AsyncMock()
    engine._stop_tool_bridge = AsyncMock()
    await engine._cleanup()
    assert own.calls == [('close', None)]
    assert unrelated.calls == []
