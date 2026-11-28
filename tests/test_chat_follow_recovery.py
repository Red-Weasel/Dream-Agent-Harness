"""Real Chat streaming/layout transitions; synthetic provider events only."""
import importlib.util
import shutil

import pytest
from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat  # noqa: F401
from test_chat_streaming import FRAMES, GAP, LONG, TOP, at_latest, streaming, wheel_up
from test_chat_webkit import desktop  # noqa: F401


@pytest.mark.parametrize('lines', [2, 8])
@pytest.mark.parametrize('width', [1100, 390])
async def test_editing_multiline_draft_does_not_stop_stream_following(chat, lines, width):
    srv, page, _, _ = chat
    await page.set_viewport_size({'width': width, 'height': 800})
    await streaming(srv, page)
    await at_latest(page)
    draft = page.locator('#input')
    text = '\n'.join(f'Unsent steering line {n}' for n in range(lines))
    await draft.fill(text)
    await at_latest(page)
    await draft.press('x')
    srv.bus.publish(Event('text_delta', '\n\nStill following while I write my draft.\n\n' + LONG))
    await expect(page.locator('#stream .msg.dream .body')).to_contain_text('Still following while I write my draft.')
    await page.evaluate(FRAMES)
    assert await page.evaluate(GAP) <= 2, await page.evaluate('({followingFeed,lastScrollTop,top:main.scrollTop,height:main.scrollHeight,visible:main.clientHeight})')
    await expect(draft).to_have_value(text + 'x')


async def test_resizing_draft_keeps_history_reader_in_place(chat):
    srv, page, _, _ = chat
    await streaming(srv, page)
    draft = page.locator('#input')
    await draft.fill('\n'.join(f'Unsent line {n}' for n in range(8)))
    await at_latest(page)
    reading = await wheel_up(page, 600)
    await draft.press('x')
    srv.bus.publish(Event('text_delta', '\n\nI am still reading earlier messages.\n\n' + LONG))
    await expect(page.locator('#stream .msg.dream .body')).to_contain_text('I am still reading earlier messages.')
    await page.evaluate(FRAMES)
    assert abs(await page.evaluate(TOP) - reading) <= 2
    await expect(page.locator('#to-latest')).to_be_visible()


@pytest.mark.skipif(importlib.util.find_spec('gi') is None or shutil.which('broadwayd') is None,
                    reason='requires system GTK bindings and a private Broadway display')
async def test_native_chat_follows_while_composing_multiline_draft(desktop):
    srv, wk, _, _ = desktop
    await wk.js("(() => { window.DreamWorkspace.navigate('chat');return true; })()")
    await wk.wait("document.getElementById('main').clientHeight > 100")
    await srv._accept_prompt('Keep writing while I compose a correction.')
    srv.bus.publish(Event('text_delta', LONG))
    await wk.wait("document.getElementById('main').scrollHeight > document.getElementById('main').clientHeight")
    bottom = "(m=>m.scrollHeight-m.scrollTop-m.clientHeight<=2)(document.getElementById('main'))"
    await wk.wait(bottom)
    await wk.js("(() => { const input=document.getElementById('input');input.value='Draft line\\n'.repeat(8);input.dispatchEvent(new Event('input'));return true; })()")
    await wk.wait(bottom)
    await wk.js("(() => { const input=document.getElementById('input');input.value+='x';input.dispatchEvent(new Event('input'));return true; })()")
    srv.bus.publish(Event('text_delta', '\n\nNative latest line.\n\n' + LONG))
    await wk.wait("document.querySelector('#stream .msg.dream .body').textContent.includes('Native latest line.')")
    await wk.wait(bottom)
    assert await wk.js("document.getElementById('input').value.endsWith('x')")


async def test_follow_survives_preview_replacement_and_continued_reply(chat):
    srv, page, _, _ = chat
    await streaming(srv, page)
    await at_latest(page)
    for index in range(3):
        srv.bus.publish(Event('tool_preview', '\n'.join(f'preview {n}' for n in range(100))))
        await expect(page.locator('.tool-preview')).to_be_visible()
        await at_latest(page)
        srv.bus.publish(Event('tool_use', {'id': f'call-{index}', 'name': 'read_file', 'input': {'path': 'fixture.txt'}}))
        srv.bus.publish(Event('tool_result', {'id': f'call-{index}', 'content': 'Fixture content', 'is_error': False}))
        srv.bus.publish(Event('thinking_delta', f'Checking step {index}'))
        srv.bus.publish(Event('text_delta', f'\n\nContinuation {index}\n\n' + LONG))
        await expect(page.locator('#stream .msg.dream').last).to_contain_text(f'Continuation {index}')
        await page.evaluate(FRAMES)
        assert await page.evaluate(GAP) <= 2


@pytest.mark.parametrize('away', ['deepsleep', 'nested'])
async def test_follow_survives_leaving_chat_during_stream(chat, away):
    srv, page, _, _ = chat
    await streaming(srv, page)
    await at_latest(page)
    await page.locator(f'#dream-nav-{away}').click()
    srv.bus.publish(Event('text_delta', '\n\nArrived while away.\n\n' + LONG))
    await expect(page.locator('#stream .msg.dream .body')).to_contain_text('Arrived while away.')
    await page.locator('#dream-nav-chat').click()
    await expect(page.locator('#main')).to_be_visible()
    await page.evaluate(FRAMES)
    assert await page.evaluate(GAP) <= 2
