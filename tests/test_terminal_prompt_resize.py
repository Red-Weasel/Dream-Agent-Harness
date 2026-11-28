"""Idle Dream prompts consumed by the shipped xterm over a real, isolated PTY."""
import asyncio
import os
import re

from playwright.async_api import expect

from test_deepsleep_live_integration import (
    NORMAL_BUFFER_CAPTURE,
    eventually,
    factory_page,
    live_factory,
    terminal_card,
    workflow_input_ready,
)


async def test_idle_prompt_resize_keeps_single_prompt_and_draft(tmp_path, monkeypatch):
    runtime, workspace = tmp_path / 'runtime', tmp_path / 'sample-repo'
    runtime.mkdir()
    workspace.mkdir()
    async with live_factory(
        runtime, workspace, monkeypatch, 'idle-resize-fixture',
    ) as (server, url, http):
        node = await server._board().create({
            'provider': 'machx', 'profile': 'dream', 'model': 'controlled-model',
        })
        await eventually(lambda: node.state == 'ready')
        async with factory_page(url, 1400, 950, capture=NORMAL_BUFFER_CAPTURE) as (page, errors):
            card = terminal_card(page, node)
            await workflow_input_ready(card)
            await page.wait_for_function('window.terminals?.length && transcript().includes("you ›")')
            sizes = [(720, 540), (400, 800), (940, 700), (360, 340)]
            display = card.get_by_label('Display for ' + node.title, exact=True)

            idle_prompt = """() => {
                const b = terminals[0].buffer.active;
                return b.getLine(b.baseY + b.cursorY)?.translateToString(true).trim() === 'you ›';
            }"""
            current_draft = r"""() => {
                const t = terminals[0], b = t.buffer.active;
                const lines = Array.from({length: t.rows - b.cursorY}, (_, i) =>
                    b.getLine(b.baseY + b.cursorY + i)?.translateToString(true) || '');
                return lines.join('').replace(/\s+/g, '').includes('_DRAFT_END');
            }"""
            slash_menu = r"""() => {
                const t = terminals[0], b = t.buffer.active;
                const lines = Array.from({length: t.rows}, (_, i) =>
                    b.getLine(b.viewportY + i)?.translateToString(true) || '');
                const prompts = lines.filter(line => line.trim() === 'you › /');
                const prompt = lines.findIndex(line => line.trim() === 'you › /');
                return prompts.length === 1 && lines.slice(prompt + 1).some(line => /^\s*\/help\b/.test(line));
            }"""

            async def resize(width, height, ready=idle_prompt):
                previous = await page.evaluate('[terminals[0].cols, terminals[0].rows]')
                changed = (node.layout['width'], node.layout['height']) != (width, height)
                node.layout.update(width=width, height=height)
                await card.evaluate(
                    '(el,size)=>{el.style.width=size[0]+"px";el.style.height=size[1]+"px";}',
                    [width, height])
                if changed:
                    await page.wait_for_function(
                        "([c,r]) => terminals[0].cols !== c || terminals[0].rows !== r", arg=previous)
                cols, rows = await page.evaluate('[terminals[0].cols, terminals[0].rows]')
                await eventually(lambda: os.get_terminal_size(node.master) == (cols, rows))
                await page.wait_for_function(ready, timeout=5000)
                return await page.evaluate('transcript()')

            async def switch_displays():
                for mode in ('conversation', 'activity', 'terminal'):
                    await display.select_option(mode)
                    await expect(card).to_have_attribute('data-text-layout', mode)
                    await asyncio.sleep(.3)

            for width, height in sizes * 3:
                text = await resize(width, height)
                assert text.count('you ›') == 1, (width, height, text)

            await resize(940, 700)
            await card.locator('.xterm-helper-textarea').focus()
            draft = '/help DRAFT_BEGIN_' + '界0123456789' * 15 + '_DRAFT_END'
            await page.keyboard.type(draft)
            await asyncio.sleep(.3)
            assert (await page.evaluate('transcript()')).count('DRAFT_BEGIN_') == 1
            for _ in range(10):
                await page.keyboard.press('ArrowLeft')
            for width, height in sizes * 2:
                await resize(width, height, current_draft)
                await page.keyboard.type('CARET')
                await asyncio.sleep(.1)
                compact = ''.join((await page.evaluate('transcript()')).split())
                assert 'DRAFT_BEGIN_' in compact and compact.count('DRAFT_END') == 1, (width, height, compact)
                assert 'CARET_DRAFT_END' in compact, (width, height, compact)
                for _ in range(5):
                    await page.keyboard.press('Backspace')
            await switch_displays()
            await card.locator('.xterm-helper-textarea').focus()
            await page.keyboard.type('VIEW_CARET')
            await asyncio.sleep(.1)
            assert 'VIEW_CARET_DRAFT_END' in ''.join((await page.evaluate('transcript()')).split())
            for _ in range(10):
                await page.keyboard.press('Backspace')
            await resize(940, 700, current_draft)
            await page.keyboard.press('Enter')
            await page.wait_for_function('transcript().includes("show this")')
            await asyncio.sleep(.2)
            history = await page.evaluate('transcript()')
            assert ''.join(history.split()).count(''.join(draft.split())) == 1

            await page.keyboard.type('/')
            await page.wait_for_function('transcript().toLowerCase().includes("show terminal commands")')
            for width, height in sizes:
                assert (await resize(width, height, slash_menu)).count('DRAFT_BEGIN_') == 1
            await page.keyboard.press('Escape')
            await page.keyboard.press('Control+u')
            await page.keyboard.type('/help')
            await page.keyboard.press('Enter')
            await asyncio.sleep(.4)
            await switch_displays()
            text = await resize(720, 540)
            assert text.count('you ›') == 3, text
            assert ''.join(text.split()).count(''.join(draft.split())) == 1, text
            assert any(row.strip() == 'you › /help' for row in text.splitlines()), text
            assert sum(bool(re.fullmatch(r'\s*/help\s+show this\s*', row)) for row in text.splitlines()) == 2, text

            await card.locator('.ds-terminal').hover()
            await page.mouse.wheel(0, -32)
            await page.wait_for_function('''() => {
                const b = terminals[0].buffer.active;
                return b.viewportY > 0 && b.viewportY < b.baseY;
            }''')
            await asyncio.sleep(.3)  # Let the wheel's viewport settle before capturing its row.
            assert await page.evaluate('''() => {
                const t = terminals[0], b = t.buffer.active;
                if (b.viewportY <= 0 || b.viewportY >= b.baseY) return false;
                window.resizeAnchor = t.registerMarker(b.viewportY - b.baseY - b.cursorY);
                return !!window.resizeAnchor;
            }''')
            for width, height in sizes:
                await resize(width, height)
                await page.wait_for_function('''() => {
                    const b = terminals[0].buffer.active;
                    return !resizeAnchor.isDisposed && b.viewportY === Math.min(resizeAnchor.line, b.baseY);
                }''')
            await card.get_by_role('button', name='Follow latest output in ' + node.title, exact=True).click()
            await resize(720, 540)
            assert await page.evaluate('terminals[0].buffer.active.viewportY === terminals[0].buffer.active.baseY')
            await card.screenshot(path=str(tmp_path / 'idle-resize-after.png'))
            assert http.requests == []
            assert not errors
    assert node.process.returncode is not None and node.master is None
