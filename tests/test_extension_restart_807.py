"""Clean-process Settings switch round trip with an actual local stdio MCP server."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from playwright.async_api import async_playwright, expect

from mcp_eras import stdio_handshake_server
from test_studio_controls import open_controls


BUILTIN = 'web_search'
EXTERNAL = 'fixture__echo'


def test_builtin_and_mcp_switches_survive_restart(tmp_path):
    server = stdio_handshake_server(tmp_path / 'echo_server.py', log=tmp_path / 'mcp.log')
    config = tmp_path / 'mcp.json'
    config.write_text(json.dumps({'servers': [{'name': 'fixture', 'command': sys.executable, 'args': [str(server)]}]}))
    env = {**os.environ, 'DREAM_EXTENSION_SETTINGS': str(tmp_path / 'extensions.json'),
           'DREAM_MCP_CONFIG': str(config), 'DREAM_SKILL_DIRS': ''}
    for phase in ('disable', 'restore'):
        child = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(tmp_path), phase],
                               env=env, capture_output=True, text=True, timeout=60)
        assert child.returncode == 0, f'{phase}:\n{child.stdout}\n{child.stderr}'
    calls = (tmp_path / 'mcp.log').read_text().splitlines()
    assert calls.count('tools/list') == 2 and calls.count('tools/call') == 1


async def exercise_settings(workspace, phase):
    from dream import config, extensions, plugins
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    from dream.mcp_client import McpClients, load_config
    from dream.tools.registry import build
    from dream.tui.app import App

    config.DATA_DIR = workspace
    config.CUSTOM_TOOLS_DIR = workspace / 'custom'
    plugins.load = lambda: ([], [])
    plugins.loaded = lambda: []
    assert not extensions._RUNTIME  # a genuinely fresh process

    def row(name):
        return next(r for r in extensions.catalog()['extensions'] if r['id'] == 'tool:' + name)

    clients = McpClients()
    if phase == 'disable':
        tools, warnings = await clients.start(extensions.filter_mcp_configs(load_config(config.MCP_CONFIG_PATH)[0]))
        assert not warnings, warnings
        assert {BUILTIN, EXTERNAL} <= set(build(extra_tools=tools)['names'])
    else:
        assert not row(BUILTIN)['enabled'] and row(BUILTIN).get('installed') is not False
        assert row(EXTERNAL)['operation_unverified'] and not row(EXTERNAL)['enabled']
        # A configured server accounts for a preference, not a discovered tool.
        assert not clients.servers
        assert row('removed_tool')['installed'] is False
        assert row('removed_app__echo')['installed'] is False

    async def control(payload):
        if payload.get('action') == 'extension':
            return await App._runtime_control(SimpleNamespace(_factory_scoped_payload=lambda data: data), payload)
        return {}  # Unrelated chat controls do not need a model or desktop.

    server = StudioServer(EventBus(), session={'workspace': str(workspace), 'provider': 'test', 'model': 'fixture'},
                          on_control=control)
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=['--disable-gpu'])
            try:
                page = await browser.new_page()
                await open_controls(page, url.replace('/#', '/?companion=1#'), 'Extensions')
                for name in (BUILTIN, EXTERNAL):
                    switch = page.get_by_role('switch', name=f'{name} enabled', exact=True)
                    await expect(switch).to_be_enabled()
                    await expect(switch).to_have_attribute('aria-checked', 'true' if phase == 'disable' else 'false')
                    if phase == 'restore' and name == EXTERNAL:
                        await expect(switch).to_have_accessible_description('Saved override: off. Dream has not discovered this operation in the current runtime.')
                    await switch.click()
                    await expect(switch).to_have_attribute('aria-checked', 'false' if phase == 'disable' else 'true')
                if phase == 'restore':
                    await expect(page.get_by_role('switch', name='removed_tool enabled', exact=True)).to_be_disabled()
                    await expect(page.get_by_role('switch', name='removed_app__echo enabled', exact=True)).to_be_disabled()
                    parent = page.get_by_role('switch', name='fixture enabled', exact=True)
                    operation_switch = page.get_by_role('switch', name=f'{EXTERNAL} enabled', exact=True)
                    await parent.click()
                    await expect(operation_switch).to_be_disabled()
                    await expect(operation_switch).to_have_attribute('aria-checked', 'false')
                    assert row(EXTERNAL)['override'] is True
                    await parent.click()
                    await expect(operation_switch).to_be_enabled()
                    await expect(operation_switch).to_have_attribute('aria-checked', 'true')
            finally:
                await browser.close()
        if phase == 'disable':
            assert {BUILTIN, EXTERNAL}.isdisjoint(build(extra_tools=tools)['names'])
            extensions.set_enabled('tool:removed_tool', False)
            extensions.set_enabled('mcp:removed_app', False)
            extensions.set_enabled('tool:removed_app__echo', False)
        else:
            assert not clients.servers  # catalog + switch did not start the server
            tools, warnings = await clients.start(extensions.filter_mcp_configs(load_config(config.MCP_CONFIG_PATH)[0]))
            assert not warnings, warnings
            built = build(extra_tools=tools)
            assert {BUILTIN, EXTERNAL} <= set(built['names'])
            assert not row(EXTERNAL).get('operation_unverified')
            operation = next(t for t in built['tools'] if t.name == EXTERNAL)
            result = await operation.handler({'text': 'restored'})
            assert not result.get('is_error') and result['content'][0]['text'] == 'old:restored'
            extensions.set_enabled('mcp:fixture', False)
            assert not row(EXTERNAL)['enabled'] and row(EXTERNAL)['parent'] == 'mcp:fixture'
            assert (await operation.handler({'text': 'blocked'}))['is_error']
    finally:
        await server.stop()
        await clients.stop()


if __name__ == '__main__':
    asyncio.run(exercise_settings(Path(sys.argv[1]), sys.argv[2]))
