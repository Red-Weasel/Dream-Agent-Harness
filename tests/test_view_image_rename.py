"""Image inspection has one name across discovery and execution."""
from types import SimpleNamespace
import pytest
from PIL import Image
from dream import extensions
from dream.core import policy
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.tools import vision
from dream.tools.context import ToolContext, bind_context


def backend():
    provider = SimpleNamespace(key='machx', label='fixture', base_url='http://x/v1',
                               api_key=lambda: 'none', multimodal=True)
    return OpenAICompatBackend(provider=provider, model='fixture', system_prompt='fixture',
        tools=[vision.view_image], permission_cb=None, discovery_mode='descriptions')


def test_only_canonical_image_name_exists():
    assert not hasattr(vision, 'see')
    assert list(backend().tools_by_name) == ['view_image']
    assert policy.capability('view_image') == policy.READONLY
    assert policy.capability('see') == policy.MUTATING
    assert policy.capability('mcp__foreign__view_image') == policy.MUTATING


@pytest.mark.parametrize('wrapped', [False, True])
async def test_canonical_name_delivers_pixels(tmp_path, wrapped):
    Image.new('RGB', (8, 8), 'red').save(tmp_path / 'fixture.png')
    name, args = 'view_image', {'path': 'fixture.png'}
    if wrapped:
        name, args = 'tool_call', {'name': name, 'arguments': args}
    with bind_context(ToolContext(None, None, None, 'rename', workspace=tmp_path, multimodal=True)):
        result, failed = await backend()._exec_tool(name, args)
    assert not failed and len(result.images) == 1


@pytest.mark.parametrize('wrapped', [False, True])
async def test_old_name_cannot_execute_or_discover(wrapped, tmp_path):
    Image.new('RGB', (8, 8), 'red').save(tmp_path / 'fixture.png')
    b = backend()
    name, args = 'see', {'path': str(tmp_path / 'fixture.png')}
    if wrapped:
        name, args = 'tool_call', {'name': name, 'arguments': args}
    _, failed = await b._exec_tool(name, args)
    assert failed
    _, failed = b._discovery_lookup('see', '')
    assert failed


async def test_scope_does_not_translate_old_name():
    b = backend()
    text, failed = await b._exec_tool('view_image', {'path': 'must-not-read.png'}, allowed={'see'})
    assert failed and 'not available' in text
    b.tool_scope = frozenset({'see'})
    assert 'view_image' not in str(b._request_tools())
    assert b._subagent_tool_names(SimpleNamespace(tool_names=('see',))) == []
    assert b._subagent_tool_names(SimpleNamespace(tool_names=('view_image',))) == ['view_image']


def test_toggle_does_not_write_old_override():
    extensions.set_enabled('tool:view_image', False)
    assert not extensions.tool_enabled(vision.view_image)
    assert 'tool:see' not in extensions.settings()['overrides']
    extensions.clear_override('tool:view_image')
    assert extensions.tool_enabled(vision.view_image)


@pytest.mark.parametrize('name,args', [('see', {'path': 'must-not-read.png'}),
    ('view_image', {'paths': 'wrong type'}), ('view_image', {'paths': ['x'] * 7})])
async def test_parent_bridge_rejects_invalid_calls_before_callback(name, args):
    from test_sdk_see_image_delivery import bridge_for
    calls = []
    async def call(tool_name, arguments):
        calls.append(tool_name)
        raise AssertionError('invalid call reached callback')
    async with bridge_for([vision.view_image], call) as client:
        result = await client.call_tool(name, args)
    assert result.is_error and calls == []


async def test_sdk_only_executes_canonical_name(tmp_path):
    from dream.core.sdk_mcp_server import create_sdk_mcp_server
    from test_sdk_external_schema import call, listed
    Image.new('RGB', (8, 8), 'blue').save(tmp_path / 'fixture.png')
    server = create_sdk_mcp_server('image-fixture', tools=[extensions.guard_tool(vision.view_image)])
    assert [t.name for t in await listed(server)] == ['view_image']
    with bind_context(ToolContext(None, None, None, 'rename', workspace=tmp_path, multimodal=True)):
        assert (await call(server, 'see', {'path': 'fixture.png'})).is_error
        assert (await call(server, 'view_image', {'paths': 'invalid'})).is_error
        result = await call(server, 'view_image', {'path': 'fixture.png'})
        assert not result.is_error and any(c.type == 'image' for c in result.content)


def test_preset_selection_uses_exact_name():
    from dream import presets
    for name in ('see', 'view_image'):
        assert presets.keeps_tool(vision.view_image, {'tools': frozenset({name}),
            'mcp': frozenset(), 'plugins': frozenset()}) is (name == 'view_image')


async def test_engine_bridge_requires_exact_name_and_validates_before_permission(tmp_path):
    from dream.core.engine import Engine
    image = tmp_path / 'fixture.png'
    Image.new('RGB', (8, 8), 'green').save(image)
    engine = Engine.__new__(Engine)
    engine._started = True
    engine._session_tools = {'view_image': extensions.guard_tool(vision.view_image)}
    engine.backend = SimpleNamespace()
    authorized = []
    async def authorize(name, arguments):
        authorized.append(name)
        return True
    engine._authorize_tool = authorize
    with bind_context(ToolContext(None, None, None, 'rename', workspace=tmp_path, multimodal=True)):
        assert (await engine._call_bridge_tool('see', {'path': image.name}))['is_error']
        assert (await engine._call_bridge_tool('view_image', {'paths': 'invalid'}))['is_error']
        assert authorized == []
        result = await engine._call_bridge_tool('view_image', {'path': image.name})
        assert any(c['type'] == 'image' for c in result['content'])
        assert authorized == ['view_image']
