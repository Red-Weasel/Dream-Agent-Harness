"""Real Chromium checks for populated workspaces, with fixture-only model output."""
import re
from test_workspace_library_ui import library
from test_desktop_chat import chat
from dream.core.backends.base import Event
from playwright.async_api import expect
from chat_more import more

async def test_atmosphere(library, tmp_path):
    srv, page, prompts, _, _ = library
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    prompt = 'Build a quiet place for ideas to become real.'
    draft = 'Keep the eclipse atmosphere in the workspace'
    await srv._accept_prompt(prompt)
    srv.bus.publish(Event('text_delta',
        '## Your workspace is ready\n\n'
        'The project keeps your notes, conversations, and working files together. '
        'We can shape the next version here.\n\n'
        '- Review the project instructions\n- Sketch the first screen\n- Keep the draft available as we work'))
    srv.bus.publish(Event('result', {}))
    await expect(page.locator('#stream')).to_contain_text('Your workspace is ready')
    editor = page.locator('#input')
    await editor.fill(draft)
    fibers = page.locator('.split > .dream-fibers')
    art = fibers.locator('img')
    await expect(art).to_be_visible()
    assert await art.evaluate(
        "async i => { await i.decode(); return new URL(i.currentSrc).pathname; }"
    ) == '/assets/dream-fibers.png'

    for width, height in [(1280, 800), (720, 520), (390, 844)]:
        await page.set_viewport_size({'width': width, 'height': height})
        await page.locator('#dream-nav-chat').click()
        await page.screenshot(path=str(tmp_path / f'dream-atmosphere-chat-{width}.png'))
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await expect(editor).to_be_visible()
        for view in ('projects', 'skills'):
            await page.locator('#dream-nav-' + view).click()
            panel = page.locator('#dream-' + view + '-page')
            await panel.locator('.library-list button[data-key]').first.click()
            if view == 'projects':
                await expect(panel.locator('.library-detail h2')).to_have_text('Alpha')
            else:
                await expect(panel.get_by_label('Skill Markdown', exact=True)).to_have_value(
                    re.compile('Full instructions beyond the catalog.'))
            await expect(panel.locator('.library-status')).not_to_contain_text('Reading')
            await page.screenshot(path=str(tmp_path / f'dream-atmosphere-{view}-{width}.png'))
            assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')

    await page.set_viewport_size({'width': 1280, 'height': 800})
    await page.locator('#dream-nav-chat').click()
    srv.bus.publish(Event('studio', {
        'op': 'show', 'path': 'fixture.html',
        'content': '<!doctype html><html><body style="background:#fff;color:#142138;padding:32px;font-family:serif">'
                   '<h1>Working artifact</h1><p>This preview keeps its own colors and typography.</p></body></html>',
    }))
    frame = page.frame_locator('#artbody iframe')
    await expect(frame.locator('h1')).to_have_text('Working artifact')
    await expect(frame.locator('body')).to_have_css('color', 'rgb(20, 33, 56)')
    await page.screenshot(path=str(tmp_path / 'dream-atmosphere-studio-1280.png'))
    for width, height in [(720, 520), (390, 844)]:
        await page.set_viewport_size({'width': width, 'height': height})
        await page.locator('#dream-nav-studio').click()
        await page.locator('#art-home-list .art-row', has_text='fixture.html').get_by_role(
            'button', name='Open', exact=True).click()
        await expect(frame.locator('h1')).to_be_visible()
        await expect(editor).to_be_hidden()
        await page.screenshot(path=str(tmp_path / f'dream-atmosphere-studio-{width}.png'))
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')

    await page.set_viewport_size({'width': 1280, 'height': 800})
    await page.locator('#dream-nav-chat').click()
    await page.emulate_media(reduced_motion='no-preference')
    await expect(fibers.locator('canvas')).to_be_visible()
    await page.emulate_media(reduced_motion='reduce')
    await expect(art).to_be_visible()
    await expect(fibers.locator('canvas')).to_be_hidden()
    await page.wait_for_function('DreamFibers.snapshot().reduced')
    await editor.focus()
    await expect(editor).to_be_focused()
    await expect(page.locator('footer .composer')).to_have_css('border-top-color', 'rgb(240, 96, 158)')
    await page.keyboard.press('Tab')
    attach = page.get_by_role('button', name='Attach files', exact=True)
    await expect(attach).to_be_focused()
    await expect(attach).to_have_css('outline-style', 'solid')

    await more(page, 'dream-inspect-toggle')
    inspector = page.locator('#dream-inspector')
    atmosphere = inspector.get_by_role('button', name='Quiet / atmospheric', exact=True)
    await atmosphere.click()
    await expect(page.locator('html')).to_have_attribute('data-atmosphere', 'quiet')
    await expect(fibers).to_be_hidden()
    await expect(page.locator('.split')).to_have_css('background-image', 'none')
    await atmosphere.click()
    await expect(art).to_be_visible()
    await inspector.get_by_role('button', name='Use classic presentation', exact=True).click()
    await expect(fibers).to_be_hidden()
    await expect(page.locator('.split')).to_have_css('background-image', 'none')
    await expect(editor).to_have_value(draft)
    assert prompts == [prompt]
    assert errors == []
