"""Actual Dream REPL menus through the shipped terminal, with zero model turns."""
import re

from test_deepsleep_live_integration import (
    eventually,
    factory_page,
    live_factory,
    terminal_card,
    workflow_input_ready,
)
from test_turn_prompt_box_page import CAPTURE


def plain(text):
    return re.sub(r'\s+', '', re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)).lower()


async def test_actual_repl_slash_completion_model_dialog_and_cancel(tmp_path, monkeypatch):
    runtime, workspace = tmp_path / 'isolated-runtime', tmp_path / 'workspace'
    runtime.mkdir()
    workspace.mkdir()
    async with live_factory(runtime, workspace, monkeypatch, 'menu-fixture') as (server, url, http):
        node = await server._board().create({
            'provider': 'machx', 'profile': 'dream', 'model': 'controlled-model',
        })
        await eventually(lambda: node.state == 'ready')
        async with factory_page(url, 1400, 950, capture=CAPTURE) as (page, errors):
            card = terminal_card(page, node)
            await workflow_input_ready(card)
            idle = """() => {
              if (fixtureTerminals.length !== 1) return false;
              const b = fixtureTerminals[0].buffer.active;
              return b.type === 'normal' &&
                b.getLine(b.baseY + b.cursorY)?.translateToString(true).trim() === 'you ›';
            }"""
            await page.wait_for_function(idle)
            await card.locator('.xterm-helper-textarea').focus()
            await page.keyboard.type('/')
            await page.wait_for_function(
                r"""cellOf('/help') !== null &&
                bufferText().replace(/\s+/g, '').toLowerCase().includes('showterminalcommands')""")
            await page.keyboard.press('Escape')
            await page.keyboard.press('Control+u')
            await page.keyboard.type('/model')
            await page.keyboard.press('Enter')
            await page.wait_for_function(
                "fixtureTerminals[0].buffer.active.type === 'alternate'"
                " && bufferText().includes('Choose model')"
                " && bufferText().includes('controlled-model')")
            await page.screenshot(path=str(tmp_path / 'dream-model-picker-real.png'))

            await page.keyboard.press('Escape')
            await page.wait_for_function(idle)
            before = node.terminal_sequence
            await page.keyboard.type('/help')
            await page.keyboard.press('Enter')
            await eventually(lambda: 'chooseorswitchmodel' in plain(''.join(
                seg['data'] for seg in node.terminal_snapshot() if seg['sequence'] > before)))
            await page.wait_for_function(
                r"""bufferText().replace(/\s+/g, '').toLowerCase().includes('chooseorswitchmodel')""")
            assert http.requests == []
            assert not errors
    assert node.process.returncode is not None and node.master is None
