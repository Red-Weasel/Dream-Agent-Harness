"""Full Studio shell with six owned PTYs; no provider generation or owner process."""
import os
import re
import sys
import threading

import pytest
from playwright.async_api import expect

from test_deepsleep_live_integration import (
    eventually,
    factory_page,
    live_factory,
    terminal_card,
    workflow_input_ready,
)
from test_workflow_terminal_live import StreamingHTTP


@pytest.mark.parametrize('size', [(2348, 1251), (1920, 1080)])
async def test_six_owned_pty_layouts_input_stream_and_empty_space(tmp_path, monkeypatch, size):
    monkeypatch.delenv('NO_COLOR', raising=False)
    runtime, workspace = tmp_path / 'runtime', tmp_path / 'sample-repo'
    runtime.mkdir()
    workspace.mkdir()
    script = tmp_path / 'local_terminal.py'
    script.write_text(
        "import sys\n"
        "print('Local terminal fixture — no provider connection', flush=True)\n"
        "for line in sys.stdin:\n"
        " print('ECHO_RECEIVED '+line.strip(), flush=True)\n"
    )
    monkeypatch.setattr('dream.gui.deepsleep.native_launch', lambda *args, **kwargs: (
        [sys.executable, '-u', str(script)], dict(os.environ, TERM='xterm-256color')))
    capture = r'''
window.fixtureTerminals = new Map();
const Base = window.Terminal;
window.Terminal = class extends Base {
  open(parent) {
    super.open(parent);
    fixtureTerminals.set(this.element.closest('[data-node]').dataset.node, this);
  }
};
window.bufferText = id => {
  const b = fixtureTerminals.get(id).buffer.normal;
  return Array.from({length: b.length}, (_, j) => b.getLine(j).translateToString(true)).join('\n');
};
'''
    async with live_factory(
        runtime, workspace, monkeypatch, 'polish-owned-fixture', handler=StreamingHTTP,
        release_stream=threading.Event(),
    ) as (server, url, http):
        board = server._board()
        owned = []
        for i in range(6):
            managed = i % 2 == 0
            node = await board.create({
                'provider': 'machx' if managed else ('anthropic', 'antigravity', 'grok')[i // 2],
                'profile': 'dream' if managed else 'native',
                'model': 'controlled-model' if managed else '',
            })
            await eventually(lambda: node.state == 'ready')
            owned.append(node)
        try:
            await eventually(lambda: all(node.state == 'ready' for node in owned))
        except AssertionError as error:
            raise AssertionError([
                (node.profile, node.state, node.output[-1800:]) for node in owned
            ]) from error
        async with factory_page(url, *size, capture=capture, reduced_motion='reduce') as (page, errors):
            workflow_ids = [node.id for node in owned[::2]]
            await page.wait_for_function(
                'ids => window.fixtureTerminals?.size === 6 && ids.every(id => '
                'fixtureTerminals.has(id) && bufferText(id).includes("you"))', arg=workflow_ids)
            await page.evaluate('() => { window.originalTerminals = new Map(fixtureTerminals); }')
            tile = page.get_by_role('button', name='Tile terminals', exact=True)
            await tile.click()
            await expect(tile).to_be_enabled()
            await expect(page.locator('.ds-feedback')).to_have_text(
                'Terminals tiled. Drag or resize any pane to adjust it.')
            await expect(page.get_by_role('button', name='Characters', exact=True)).to_have_count(0)
            await expect(page.locator('#dream-deepsleep')).to_have_attribute('data-skin', 'terminal')

            cards = page.locator('.ds-node')
            await expect(cards).to_have_count(6)
            rects = await cards.evaluate_all(
                'cards => cards.map(card => card.getBoundingClientRect().toJSON())')
            for index, a in enumerate(rects):
                for b in rects[index + 1:]:
                    assert (a['right'] <= b['left'] or b['right'] <= a['left'] or
                            a['bottom'] <= b['top'] or b['bottom'] <= a['top']), (a, b)
            workflows = [terminal_card(page, node) for node in owned[::2]]
            native = [terminal_card(page, node) for node in owned[1::2]]
            for card in native:
                await expect(card.locator('select[aria-label^="Display for "]')).to_have_count(0)
                await expect(card).to_have_attribute('data-text-layout', 'terminal')

            async def set_layout(mode):
                for card, node in zip(workflows, owned[::2], strict=True):
                    picker = card.get_by_label('Display for ' + node.title, exact=True)
                    await picker.select_option(mode)
                    await expect(card).to_have_attribute('data-text-layout', mode)

            for mode in ('conversation', 'activity', 'terminal', 'conversation'):
                await set_layout(mode)
                for card in workflows:
                    await expect(card.locator('.ds-content.ds-events-empty')).to_have_count(
                        0 if mode == 'terminal' else 1)
                for card in native:
                    await expect(card.locator('.ds-content.ds-events-empty')).to_have_count(0)
                for card in await cards.all():
                    await expect(card.locator('.xterm')).to_be_visible()
                await page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
                measurements = await cards.evaluate_all('''nodes => nodes.map(node => {
                  const card = node.getBoundingClientRect();
                  const terminal = node.querySelector('.ds-terminal').getBoundingClientRect();
                  return {height: card.height, terminal: terminal.height,
                          overflow: node.scrollWidth > node.clientWidth};
                })''')
                assert all(m['terminal'] / m['height'] > .70 and not m['overflow']
                           for m in measurements), measurements

            assert await page.evaluate(
                'ids => ids.every(id => (bufferText(id).match(/you ›/g) || []).length === 1)',
                workflow_ids)
            assert http.requests == []
            await page.screenshot(path=str(tmp_path / 'six-mixed-empty.png'))

            await native[0].locator('.xterm-helper-textarea').focus()
            await page.keyboard.type('native-input-marker')
            await page.keyboard.press('Enter')
            await page.wait_for_function(
                'id => bufferText(id).includes("ECHO_RECEIVED native-input-marker")', arg=owned[1].id)

            first, node = workflows[0], owned[0]
            await workflow_input_ready(first)
            await first.locator('.xterm-helper-textarea').focus()
            await page.keyboard.type('short controlled local stream')
            await page.keyboard.press('Enter')
            try:
                await page.wait_for_function('id => bufferText(id).includes("ROW0004_")', arg=node.id)
                await set_layout('activity')
                assert not await page.evaluate('id => bufferText(id).includes("ROW0005_")', node.id)
            finally:
                http.release_stream.set()
            for mode in ('terminal', 'conversation'):
                await set_layout(mode)
            await page.wait_for_function('id => bufferText(id).includes("END_STREAM_269")', arg=node.id)
            text = await page.evaluate('id => bufferText(id)', node.id)
            assert re.findall(r'ROW(\d{4})_', text) == [f'{i:04d}' for i in range(32)]
            assert text.count('END_STREAM_269') == 1 and len(http.requests) == 1

            tools = first.get_by_role('button', name='Terminal tools for ' + node.title, exact=True)
            await tools.click()
            await first.get_by_role('button', name='Session details for ' + node.title, exact=True).click()
            drawer = page.get_by_role('dialog', name='Session details for ' + node.title, exact=True)
            await expect(drawer).to_be_visible()
            await page.screenshot(path=str(tmp_path / 'six-mixed-tools-drawer.png'))
            await drawer.get_by_role('button', name='Close session details', exact=True).click()
            await tools.click()
            await first.get_by_role('button', name='Collapse ' + node.title + ' to header', exact=True).click()
            await first.get_by_role('button', name='Expand ' + node.title + ' terminal').click()
            await first.get_by_role('button', name='Maximize ' + node.title, exact=True).click()
            await first.get_by_role('button', name='Restore ' + node.title, exact=True).click()
            assert await page.evaluate(
                'fixtureTerminals.size === 6 && '
                '[...originalTerminals].every(([id, t]) => fixtureTerminals.get(id) === t)')
            assert not errors
    assert all(node.process.returncode is not None and node.master is None for node in owned)
