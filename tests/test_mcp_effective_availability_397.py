"""Configured MCP preferences are distinct from this session's effective tools."""
import json
from types import SimpleNamespace

import pytest

from dream import config, extensions
from dream.core.engine import Engine
from dream.tools.context import ToolContext, bind_context
from dream.tools.installed_skill_tools import skill_find


async def test_a_saved_presets_file_excludes_no_server(tmp_path, monkeypatch):
    """DREAM-818: skill presets are gone. A presets file an earlier Dream left, naming no MCP server, keeps none
    from starting, and the session's status has no preset and no 'excluded' state."""
    from test_blender_live import _start_engine_until_backend
    path = config.DATA_DIR / 'config' / 'presets.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    saved = json.dumps({'active': 'Software Development', 'presets': {
        'Software Development': {'mcp': [], 'plugins': [], 'skills': [], 'tools': []}}})
    path.write_text(saved)
    def live(workspace):
        return [{'name': 'rea', 'command': 'never-run', 'args': []}], []
    instance, _, captured = await _start_engine_until_backend(tmp_path, monkeypatch, live=live)
    assert [c['name'] for c in captured['configs']] == ['rea']
    status = instance.mcp_status()
    assert 'preset' not in status
    row = next(r for r in status['servers'] if r['name'] == 'rea')
    assert row['enabled'] and 'included' not in row and row['state'] != 'excluded'
    assert 'preset' not in row['reason'].lower()
    assert path.read_text() == saved, 'the file is left as it was'


def session():
    engine = object.__new__(Engine)
    engine.session_id = 'owner'
    engine._mcp_inventory = [{'name': 'rea', 'enabled': True}]
    engine._mcp = SimpleNamespace(servers={'rea': ['status']}, _workers={}, _http_failures={})
    engine.backend = SimpleNamespace(tools=[SimpleNamespace(name='rea__status')])
    engine._session_tools = {'rea__status': engine.backend.tools[0]}
    return engine


def test_actual_tool_availability_and_disabled_execution_are_distinct(monkeypatch):
    engine = session()
    monkeypatch.setattr(extensions, 'is_enabled', lambda *args, **kwargs: True)
    row = engine.mcp_status()['servers'][0]
    assert row['state'] == 'connected' and row['discovered_count'] == row['available_count'] == 1
    monkeypatch.setattr(extensions, 'is_enabled', lambda *args, **kwargs: False)
    row = engine.mcp_status()['servers'][0]
    assert row['state'] == 'disabled' and row['available_count'] == 0


def test_discovered_tools_missing_from_backend_are_reported_not_available(monkeypatch):
    engine = session()
    monkeypatch.setattr(extensions, 'is_enabled', lambda *args, **kwargs: True)
    engine.backend.tools = []
    row = engine.mcp_status()['servers'][0]
    assert row['discovered_count'] == 1 and row['available_count'] == 0
    assert row['state'] == 'unavailable'


def test_failure_status_does_not_leak_private_connection_diagnostics(monkeypatch):
    engine = session()
    monkeypatch.setattr(extensions, 'is_enabled', lambda *args, **kwargs: True)
    engine._mcp.servers.clear()
    engine._mcp._http_failures['rea'] = 'secret-url?token=CANARY'
    row = engine.mcp_status()['servers'][0]
    assert row['state'] == 'failed'
    assert 'CANARY' not in json.dumps(row)


async def test_skill_lookup_reports_matching_mcp_without_claiming_a_skill(tmp_path, monkeypatch):
    from dream.tools import installed_skill_tools as installed
    engine = session()
    engine._mcp.servers.clear()          # configured and enabled, with no live connection in this session
    monkeypatch.setattr(extensions, 'is_enabled', lambda *args, **kwargs: True)
    monkeypatch.setattr(installed, 'installed', lambda: [])
    context = ToolContext(store=None, working=None, browser=None, session_id='owner', workspace=tmp_path)
    context.capability_lookup = engine.capability_lookup
    with bind_context(context):
        result = await skill_find.handler({'query': 'rea'})
    text = result['content'][0]['text']
    assert 'MCP' in text and 'rea' in text and 'disconnected' in text.lower() and '0 tools available' in text
    assert 'not installed' not in text.lower()


async def test_inert_mcp_tools_reach_registry_backend_and_claude_wire(tmp_path, monkeypatch):
    import sys
    from dream.mcp_client import McpClients
    from dream.tools import registry
    from dream.core.backends.openai_compat import OpenAICompatBackend, _tool_schema
    from dream.core.providers import PROVIDERS
    from test_mcp_client import _FAKE_SERVER
    from test_transport_anthropic import transport

    script = tmp_path / 'inert_mcp.py'
    script.write_text(_FAKE_SERVER)
    clients = McpClients()
    try:
        tools, _ = await clients.start([{'name': 'rea', 'command': sys.executable,
                                        'args': [str(script)], 'env': {}}])
        built = registry.build(extra_tools=tools)
        backend = OpenAICompatBackend(provider=PROVIDERS['openai'], model='model',
            system_prompt='Owner instructions', tools=built['tools'], permission_cb=None)
        offered = [_tool_schema(t) for t in backend.tools]
        body = transport().build({'model': 'model', 'messages': [{'role': 'user', 'content': 'Inspect'}],
                                  'max_tokens': 256, 'tools': offered})
        assert {'rea__dup', 'rea__solo'} <= {t['name'] for t in body['tools']}
        result = await next(t for t in built['tools'] if t.name == 'rea__solo').handler({})
        assert 'ran:solo' in result['content'][0]['text']
    finally:
        await clients.stop()


def test_newly_enabled_preference_does_not_claim_connection(monkeypatch):
    engine = session()
    engine._mcp_inventory[0]['enabled'] = False
    engine._mcp.servers.clear()
    monkeypatch.setattr(extensions, 'is_enabled', lambda *args, **kwargs: True)
    row = engine.mcp_status()['servers'][0]
    assert row['state'] == 'not_loaded' and row['available_count'] == 0


async def test_lookup_does_not_disclose_another_sessions_inventory(tmp_path, monkeypatch):
    from dream.tools import installed_skill_tools as installed
    engine = session()
    monkeypatch.setattr(extensions, 'is_enabled', lambda *args, **kwargs: True)
    monkeypatch.setattr(installed, 'installed', lambda: [])
    context = ToolContext(store=None, working=None, browser=None, session_id='different', workspace=tmp_path,
                          capability_lookup=engine.capability_lookup)
    with bind_context(context):
        result = await skill_find.handler({'query': 'rea'})
    assert 'Matching configured MCP' not in result['content'][0]['text']


def test_per_tool_disable_reduces_actual_available_count(monkeypatch):
    engine = session()
    engine._mcp.servers['rea'] = ['status', 'inspect']
    engine.backend.tools.append(SimpleNamespace(name='rea__inspect'))
    monkeypatch.setattr(extensions, 'is_enabled', lambda *args, **kwargs: True)
    monkeypatch.setattr(extensions, 'tool_enabled', lambda tool: tool.name == 'rea__inspect')
    row = engine.mcp_status()['servers'][0]
    assert row['state'] == 'connected' and row['available_count'] == 1
    assert row['tools'] == ['rea__inspect'] and row['discovered_count'] == 2
    monkeypatch.setattr(extensions, 'tool_enabled', lambda tool: False)
    row = engine.mcp_status()['servers'][0]
    assert row['state'] == 'unavailable' and row['available_count'] == 0


async def test_missing_binding_does_not_use_global_capability_fallback(tmp_path, monkeypatch):
    from dream.tools import installed_skill_tools as installed
    from dream.tools import context as contexts
    engine = session()
    monkeypatch.setattr(installed, 'installed', lambda: [])
    monkeypatch.setattr(contexts, '_CTX', ToolContext(store=None, working=None, browser=None,
        session_id='owner', workspace=tmp_path, capability_lookup=engine.capability_lookup))
    result = await skill_find.handler({'query': 'rea'})
    assert 'Matching configured MCP' not in result['content'][0]['text']
