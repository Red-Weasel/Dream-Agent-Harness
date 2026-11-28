"""Owner palette is effective in shipped Chat and Factory, without changing outputs."""
from pathlib import Path

from playwright.async_api import expect
from test_desktop_chat import chat  # noqa: F401
from test_nested_view import studio  # noqa: F401
from test_bots_look import browser  # noqa: F401
from test_chat_workbench import control_fixture
from test_chat_tools_dock import agents_fixture
from test_deepsleep_ui import board_page, add  # noqa: F401

STATIC = Path(__file__).resolve().parents[1] / 'dream/gui/static'
SAMPLE = '''([selector,property])=>{const canvas=document.createElement('canvas');canvas.width=canvas.height=1;
const ctx=canvas.getContext('2d');ctx.fillStyle=getComputedStyle(document.querySelector(selector))[property];
ctx.fillRect(0,0,1,1);return [...ctx.getImageData(0,0,1,1).data].slice(0,3)}'''


async def test_shipped_chat_uses_neutral_controls_with_rose_focus(chat, tmp_path):
    _, page, prompts, _ = chat
    await control_fixture(page, [])
    await expect(page.locator('link[href="/assets/palette.css"]')).to_have_count(1)
    account = page.locator('#dream-nav .dream-frontier-pill').first
    for status, color in [('signed_in', 'rgb(88, 201, 138)'), ('unknown', 'rgb(242, 193, 78)')]:
        await account.evaluate('(n, s) => n.dataset.accountStatus = s', status)
        await expect(account.locator('.dream-account-light')).to_have_css('background-color', color)

    sizes = [(1920, 1080), (390, 844)]
    for width, height in sizes:
        await page.set_viewport_size({'width': width, 'height': height})
        for selector, color in [
            ('body', 'rgb(0, 0, 0)'), ('.split', 'rgb(0, 0, 0)'),
            ('#main', 'rgba(0, 0, 0, 0)'), ('.composer', 'rgb(5, 5, 5)'),
            ('#send', 'rgb(5, 5, 5)'),
        ]:
            await expect(page.locator(selector)).to_have_css('background-color', color)
        await expect(page.locator('#send')).to_have_css('border-top-color', 'rgb(240, 96, 158)')
        await page.locator('#input').focus()
        await expect(page.locator('.composer')).to_have_css('border-top-color', 'rgb(240, 96, 158)')
        assert await page.locator('.composer').evaluate('n => n.scrollWidth <= n.clientWidth + 1')
        await page.screenshot(path=str(tmp_path / f'dream327-chat-{width}.png'))

    assert await page.evaluate('Boolean(window.DreamToolsDock)')
    requests = await agents_fixture(page)
    await page.get_by_role('button', name='Configure Codex agent', exact=True).click()
    await expect(page.get_by_role('tab', name='Dream Agents', exact=True)).to_have_attribute('aria-selected', 'true')
    form = page.get_by_role('form', name='Start an agent')
    provider = form.get_by_role('group', name='Provider', exact=True)
    await expect(provider.get_by_role('button', name='Codex', exact=True)).to_have_attribute('aria-pressed', 'true')
    model = form.get_by_role('combobox', name='Model', exact=True)
    effort = form.get_by_role('combobox', name='Reasoning effort', exact=True)
    await model.select_option('codex-listed')
    await effort.select_option('high')
    await expect(model).to_have_value('codex-listed')
    await expect(effort).to_have_value('high')
    await expect(form.get_by_role('textbox', name='Prompt for this agent', exact=True)).to_have_value('')
    for width, height in sizes:
        await page.set_viewport_size({'width': width, 'height': height})
        dock = page.locator('#chat-tools-dock')
        await expect(dock).to_be_visible()
        await expect(dock).to_have_css('background-color', 'rgb(5, 5, 5)')
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.screenshot(path=str(tmp_path / f'dream363-agents-palette-{width}.png'))

    await page.get_by_role('button', name='Collapse tools', exact=True).focus()
    await page.keyboard.press('Enter')
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    await expect(page.locator('#cw-tools-toggle')).to_be_focused()
    assert not requests and not prompts


async def test_factory_palette_covers_canvas_ports_and_workflow_button(board_page, tmp_path):
    page,_,errors=board_page
    # The board fixture loads the same shipped CSS; apply its real shell classes.
    await page.evaluate("document.documentElement.classList.add('dream-design','companion')")
    await page.add_style_tag(path=str(STATIC/'palette.css'))
    await add(page)
    assert await page.evaluate(SAMPLE,['#dream-deepsleep','backgroundColor']) == [0,0,0]
    assert await page.evaluate(SAMPLE,['.ds-node','backgroundColor']) == [0,0,0]
    for button in await page.locator('.ds-primary,.ds-port-pill,.ds-step-ports button').all():
        color=await button.evaluate('n=>getComputedStyle(n).backgroundColor')
        assert color == 'rgb(5, 5, 5)',color
    assert '124, 102, 61' not in await page.locator('.ds-viewport').evaluate('n=>getComputedStyle(n).backgroundImage')
    await page.screenshot(path=str(tmp_path / 'dream327-factory-1500.png'))
    assert not errors


async def test_nested_worker_send_uses_neutral_fill_on_hover_and_keyboard_focus(studio, tmp_path):
    from test_nested_view import open_nested
    from test_nested_drawer import lanes
    async with studio(width=1440) as session:
        page=await open_nested(session)
        lanes(session,2,{})
        message=page.locator('.nd-win[data-run-id="r-1"]')
        await message.get_by_label('Message 1 writer',exact=True).fill('Inspect this result')
        send=message.locator('.nd-say-send')
        await expect(send).to_be_enabled()
        for state in ['rest','hover','focus']:
            if state=='hover':await send.hover()
            if state=='focus':
                await session.page.mouse.move(0,0)
                await send.focus()
                await session.page.keyboard.press('Tab')
                await session.page.keyboard.press('Shift+Tab')
            rgb=await send.evaluate('''n=>{const c=document.createElement('canvas'),x=c.getContext('2d');x.fillStyle=getComputedStyle(n).backgroundColor;x.fillRect(0,0,1,1);return [...x.getImageData(0,0,1,1).data].slice(0,3)}''')
            assert rgb == ([16,16,16] if state in ('hover','focus') else [5,5,5]),(state,rgb)
        await page.screenshot(path=str(tmp_path / 'dream327-nested-workers.png'))


async def test_bots_ready_indicator_has_contrast_in_dark_and_light_mode(browser, tmp_path):
    from test_bots_look import open_page
    page=await open_page(browser,'?bot=writer')
    # Exercise the Ready pseudo-element with the shipped status class and token.
    await page.evaluate('''()=>{const s=document.createElement('span');s.className='bt-companion-status ready';s.id='ready-palette-fixture';s.textContent='Ready';document.querySelector('#dream-bots').append(s)}''')
    for theme,expected in [('dark','rgb(88, 201, 138)'),('light','rgb(10, 80, 155)')]:
        await page.locator('#dream-bots').evaluate('(n,t)=>n.dataset.theme=t',theme)
        assert await page.locator('#ready-palette-fixture').evaluate("n=>getComputedStyle(n,'::before').backgroundColor")==expected
    await page.locator('#dream-bots').evaluate("n=>n.dataset.theme='dark'")
    await page.screenshot(path=str(tmp_path / 'dream327-bots-1440.png'))
    await page.close()


async def test_chat_and_nested_keep_black_surfaces_and_rose_selection(chat, tmp_path):
    from dream.core.backends.base import Event
    srv, page, _, _ = chat
    await control_fixture(page, [])
    await page.locator('#input').fill('Review the local model result')
    await page.locator('#send').click()
    srv.bus.publish(Event('thinking_delta', 'Checking the tool result'))
    srv.bus.publish(Event('text_delta', 'The result is ready for review.'))
    srv.bus.publish(Event('assistant_done', {}))
    await expect(page.locator('#stream .msg.dream')).to_be_visible()
    assert await page.evaluate(SAMPLE, ['#main', 'backgroundColor']) == [0,0,0]
    assert await page.evaluate(SAMPLE, ['#dream-nav-chat', 'borderTopColor']) == [240,96,158]
    assert await page.evaluate(SAMPLE, ['#stream .msg.dream .who', 'color']) == [240,96,158]
    await page.locator('#input').focus()
    await expect(page.locator('.composer')).to_have_css('border-top-color', 'rgb(240, 96, 158)')
    for width in (1440, 390):
        await page.set_viewport_size({'width': width, 'height': 900})
        await page.screenshot(path=str(tmp_path / f'dream327-chat-active-{width}.png'))
    await page.set_viewport_size({'width': 1440, 'height': 900})
    await page.locator('#dream-nav-nested').click()
    await expect(page.locator('#dream-nested-page')).to_be_visible()
    assert await page.evaluate(SAMPLE, ['#dream-nested-page', 'backgroundColor']) == [0,0,0]
    assert await page.evaluate(SAMPLE, ['.nd-orch', 'backgroundColor']) == [0,0,0]
    assert await page.evaluate(SAMPLE, ['#dream-nav-nested', 'borderTopColor']) == [240,96,158]
    for width in (1440, 390):
        await page.set_viewport_size({'width': width, 'height': 900})
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.screenshot(path=str(tmp_path / f'dream327-nested-{width}.png'))
