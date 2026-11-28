"""Model tool routing is explicit and never falls through to a host computer."""
from types import SimpleNamespace

from dream.bots import computer_tools
from dream.bots.computers import Computers
from dream.tools.context import ToolContext, bind_context
from test_bots_computers import Runtime, Store


async def test_shell_routes_only_to_exact_bot_runtime_and_respects_human_lease():
    runtime = Runtime()
    computers = Computers(Store(), runtime, busy=lambda _: False)
    context = ToolContext(None, None, None, 'fixture', bot_computer=(computers, 'alpha'))
    with bind_context(context):
        result = await computer_tools.computer_shell.handler({'command': 'echo fixture'})
        assert not result.get('is_error')
        assert runtime.calls[0][0] == ('alpha', ['bash', '-lc', 'echo fixture'])
        cap = await computers.action('alpha', {'op': 'session', 'control': True})
        result = await computer_tools.computer_shell.handler({'command': 'echo forbidden'})
        assert result['is_error'] and len(runtime.calls) == 1
        await computers.action('alpha', {'op': 'release', 'capability': cap['capability']})
        result = await computer_tools.computer_shell.handler({'command': 'echo resumed'})
        assert not result.get('is_error') and len(runtime.calls) == 2


async def test_observation_attaches_pixels_only_to_vision_session():
    runtime = Runtime()
    computers = Computers(Store(), runtime, busy=lambda _: False)
    context = ToolContext(None, None, None, 'fixture', bot_computer=(computers, 'alpha'))
    with bind_context(context):
        result = await computer_tools.computer_observe.handler({})
        assert result['content'][1]['type'] == 'image'
        context.multimodal = False
        result = await computer_tools.computer_observe.handler({})
        assert all(item['type'] == 'text' for item in result['content'])


async def test_missing_context_never_opens_host_desktop_or_shell():
    context = ToolContext(None, None, None, 'fixture')
    with bind_context(context):
        for tool, args in [(computer_tools.computer_open, {}), (computer_tools.computer_observe, {}),
                           (computer_tools.computer_shell, {'command': 'echo forbidden'})]:
            result = await tool.handler(args)
            assert result['is_error']
