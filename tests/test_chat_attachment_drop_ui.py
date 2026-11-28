"""Dropped Chat files traverse real HTTP intake and prompt receipt, without inference."""
import re

import pytest
from playwright.async_api import async_playwright, expect

from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from lease_isolation import isolated_lease_dir  # noqa: F401


@pytest.fixture
async def drop_chat(tmp_path, monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    prompts = []
    server = StudioServer(
        EventBus(), on_prompt=prompts.append, on_control=lambda _: {},
        session={'provider': 'test', 'model': 'fixture',
                 'session_id': 'drop-fixture', 'workspace': str(workspace)},
    )
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1440, 'height': 960})
            page.set_default_timeout(4000)
            await page.goto(url.replace('/#', '/?companion=1#'))
            await expect(page.locator('#stat')).to_have_text('Ready')
            yield page, workspace, prompts
            await browser.close()
    finally:
        await server.stop()


async def drop_files(page, files):
    transfer = await page.evaluate_handle('''files => {
        const transfer = new DataTransfer();
        for (const [name, text] of files)
            transfer.items.add(new File([text], name, {type:'text/plain'}));
        return transfer;
    }''', files)
    try:
        await page.locator('#stream').dispatch_event('dragenter', {'dataTransfer': transfer})
        await expect(page.locator('body')).to_have_class(re.compile(r'file-drag-page'))
        await page.locator('#stream').dispatch_event('dragover', {'dataTransfer': transfer})
        await page.locator('#stream').dispatch_event('drop', {'dataTransfer': transfer})
    finally:
        await transfer.dispose()


@pytest.mark.parametrize('width', [1440, 390])
async def test_dropped_files_remain_staged_then_reach_prompt_with_exact_contents(drop_chat, width):
    page, workspace, prompts = drop_chat
    await page.set_viewport_size({'width': width, 'height': 960 if width > 400 else 844})
    await page.locator('#input').fill('Compare the attached notes.')
    files = [('first.txt', 'First note: alpha\n'), ('second.txt', 'Second note: βeta\n')]
    await drop_files(page, files)
    await expect(page.locator('.attachment-state')).to_have_text(['Ready', 'Ready'])
    await expect(page.locator('.attachment-name')).to_have_text([name for name, _ in files])
    await expect(page.locator('#input')).to_have_value('Compare the attached notes.')
    assert prompts == []
    for name, content in files:
        await expect(page.get_by_role('button', name='Remove ' + name, exact=True)).to_be_visible()
        assert (workspace / 'uploads' / name).read_text() == content
    await page.screenshot(path=f'/tmp/dream333-drop-ready-{width}.png', full_page=True)
    await page.locator('#send').click()
    await expect(page.locator('#stream .you')).to_have_count(1)
    assert len(prompts) == 1
    assert 'Compare the attached notes.' in prompts[0]
    assert all('uploads/' + name in prompts[0] for name, _ in files)
    await expect(page.locator('#attachments .attachment')).to_have_count(0)


async def test_rejected_drop_keeps_draft_and_blocks_send_until_removed(drop_chat, monkeypatch):
    from dream.gui import uploads

    page, workspace, prompts = drop_chat
    monkeypatch.setattr(uploads, 'MAX_FILE_BYTES', 8)
    await page.locator('#input').fill('Keep my draft and valid file.')
    await drop_files(page, [('good.txt', 'valid'), ('rejected.txt', 'too large')])
    await expect(page.locator('.attachment.failed')).to_contain_text('upload limit')
    await expect(page.locator('.attachment:not(.failed) .attachment-state')).to_have_text('Ready')
    await expect(page.locator('#send')).to_be_disabled()
    await page.locator('#input').press('Enter')
    await expect(page.locator('#input')).to_have_value('Keep my draft and valid file.')
    assert prompts == []
    assert (workspace / 'uploads' / 'good.txt').read_text() == 'valid'
    assert not (workspace / 'uploads' / 'rejected.txt').exists()
    await page.screenshot(path='/tmp/dream333-drop-rejected.png', full_page=True)
    await page.get_by_role('button', name='Remove rejected.txt', exact=True).click()
    await expect(page.locator('#send')).to_be_enabled()
    await page.locator('#send').click()
    await expect(page.locator('#stream .you')).to_have_count(1)
    assert len(prompts) == 1
    assert 'uploads/good.txt' in prompts[0]
    assert 'rejected.txt' not in prompts[0]
