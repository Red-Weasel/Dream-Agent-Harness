"""Actual Studio markup journeys, using model-free artifacts and real uploads."""
import asyncio
import re

import pytest
from playwright.async_api import expect

from chat_more import bar_action
from test_chat_artifact_panel import build, COFFEE


async def opened(build):
    scripted, page, prompts, errors = build
    await scripted.turn('Build a page', [('write_file', {'path': 'page.html', 'content': COFFEE})])
    await page.locator('.artcard .go').last.click()
    await expect(page.locator('#artbody iframe')).to_be_visible()
    await expect(await bar_action(page, '#preview-markup')).to_be_visible()     # in More on a narrow bar
    await page.keyboard.press('Escape')
    await expect(page.locator('#artmenu')).not_to_have_class(re.compile(r'\bopen\b'))
    return scripted, page, prompts


async def import_shot(page, tmp_path):
    path = tmp_path / 'preview.png'
    await page.locator('#artbody iframe').screenshot(path=str(path))
    await (await bar_action(page, '#preview-markup')).click()
    await expect(page.get_by_text('Attach a screenshot to mark up this preview', exact=True)).to_be_visible()
    await page.locator('.pm-empty input').set_input_files(path)
    await expect(page.locator('.pm-picture')).to_be_visible()
    return path


async def pin(page, text='Make this heading larger'):
    area = page.locator('.pm-picture svg')
    box = await area.bounding_box()
    await area.click(position={'x': box['width'] * .4, 'y': box['height'] * .3})
    await page.get_by_role('textbox', name='Note 1', exact=True).fill(text)


async def test_import_pin_region_draw_stage_real_attachment_without_sending(build, tmp_path):
    scripted, page, prompts = await opened(build)
    await import_shot(page, tmp_path)
    await pin(page)
    area = page.locator('.pm-picture svg')
    box = await area.bounding_box()
    for name in ('Region', 'Draw'):
        await page.get_by_role('button', name=name, exact=True).click()
        await page.mouse.move(box['x'] + box['width'] * .2, box['y'] + box['height'] * .5)
        await page.mouse.down()
        await page.mouse.move(box['x'] + box['width'] * .7, box['y'] + box['height'] * .7, steps=10)
        await page.mouse.up()
    await expect(page.locator('.pm-note-row')).to_have_count(3)
    await page.get_by_role('button', name='Remove note 2', exact=True).click()
    await expect(page.locator('.pm-note-row')).to_have_count(2)
    await page.get_by_role('textbox', name='Overall preview feedback').fill('Keep the existing palette.')
    before = len(prompts)
    await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
    await expect(page.locator('.pm-workspace')).to_be_hidden()
    await expect(page.locator('#attachments .attachment')).to_have_count(1)
    text = await page.locator('#input').input_value()
    assert 'Make this heading larger' in text and 'Version: 1' in text and 'file:page.html' in text
    assert '"kind":"draw"' in text and 'Imported screenshot' in text
    assert len(prompts) == before
    files = list((scripted.ws / 'uploads').glob('preview-feedback*'))
    assert len(files) == 1 and files[0].read_bytes().startswith(b'\x89PNG')
    assert 'allow-same-origin' not in await page.locator('#artbody iframe').get_attribute('sandbox')


async def test_failed_upload_keeps_marks_and_draft_then_retry(build, tmp_path):
    _, page, prompts = await opened(build)
    await import_shot(page, tmp_path)
    await pin(page)
    await page.route('**/api/upload?*', lambda route: route.fulfill(status=503, json={'error': 'Upload unavailable'}))
    await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
    await expect(page.locator('.pm-status')).to_have_text('Upload unavailable')
    await expect(page.get_by_role('textbox', name='Note 1', exact=True)).to_have_value('Make this heading larger')
    await expect(page.locator('#attachments .attachment')).to_have_count(0)
    await page.unroute('**/api/upload?*')
    await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
    await expect(page.locator('#attachments .attachment')).to_have_count(1)


async def test_workspace_image_captures_directly_without_import(build):
    scripted, page, prompts = await opened(build)
    await page.locator('#artbody iframe').screenshot(path=str(scripted.ws / 'picture.png'))
    await page.evaluate("openImage({path:'picture.png',stamp:'fixture-image'},false,true)")
    await expect(page.locator('#artbody>img')).to_be_visible()
    await page.wait_for_function("document.querySelector('#artbody>img').naturalWidth > 0")
    before = len(prompts)
    await (await bar_action(page, '#preview-markup')).click()
    await expect(page.locator('.pm-meta')).to_contain_text('Preview image')
    await pin(page, 'Image feedback')
    await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
    await expect(page.locator('#attachments .attachment')).to_have_count(1)
    assert len(prompts) == before
    assert 'file:picture.png' in await page.locator('#input').input_value()


async def test_delayed_upload_does_not_mutate_draft_during_concurrent_send(build, tmp_path):
    _, page, prompts = await opened(build)
    await import_shot(page, tmp_path)
    await pin(page)
    uploaded, release_upload = asyncio.Event(), asyncio.Event()
    sending_prompt, release_prompt = asyncio.Event(), asyncio.Event()

    async def delay_upload(route):
        response = await route.fetch()
        uploaded.set()
        await release_upload.wait()
        await route.fulfill(response=response)

    async def delay_prompt(route):
        sending_prompt.set()
        await release_prompt.wait()
        await route.continue_()

    await page.route('**/api/upload?*', delay_upload)
    await page.route('**/api/prompt', delay_prompt)
    before = len(prompts)
    try:
        await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
        await asyncio.wait_for(uploaded.wait(), 5)
        await page.locator('#input').fill('Separate prompt already being sent')
        await page.evaluate('void submit()')
        await asyncio.wait_for(sending_prompt.wait(), 5)
        assert await page.evaluate('sending')
        release_upload.set()
        await expect(page.locator('.pm-status')).to_have_text('Wait until the chat draft is available. Your feedback is kept.')
        await expect(page.locator('#input')).to_have_value('Separate prompt already being sent')
        await expect(page.locator('#attachments .attachment')).to_have_count(0)
        await expect(page.get_by_role('textbox', name='Note 1', exact=True)).to_have_value('Make this heading larger')
        release_prompt.set()
        await page.wait_for_function('!sending')
        assert len(prompts) == before + 1
        await page.unroute('**/api/upload?*')
        await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
        await expect(page.locator('#attachments .attachment')).to_have_count(1)
        assert len(prompts) == before + 1
    finally:
        release_upload.set()
        release_prompt.set()


async def test_attachment_capacity_filled_during_upload_preserves_feedback(build, tmp_path):
    _, page, prompts = await opened(build)
    await import_shot(page, tmp_path)
    await pin(page)
    await page.locator('#input').fill('Keep this existing draft')
    uploaded, release = asyncio.Event(), asyncio.Event()

    async def delay_upload(route):
        response = await route.fetch()
        uploaded.set()
        await release.wait()
        await route.fulfill(response=response)

    await page.route('**/api/upload?name=preview-feedback*', delay_upload)
    before = len(prompts)
    try:
        await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
        await asyncio.wait_for(uploaded.wait(), 5)
        await page.locator('#file-input').set_input_files([
            {'name': f'file-{i}.txt', 'mimeType': 'text/plain', 'buffer': b'Fixture reference'} for i in range(8)
        ])
        await expect(page.locator('#attachments .attachment')).to_have_count(8)
        await page.wait_for_function('draftAttachments.ready()')
        release.set()
        await expect(page.locator('.pm-status')).to_have_text('The chat already has 8 attachments. Remove one before adding feedback.')
        await expect(page.locator('#input')).to_have_value('Keep this existing draft')
        await expect(page.get_by_role('textbox', name='Note 1', exact=True)).to_have_value('Make this heading larger')
        await expect(page.locator('#attachments .attachment')).to_have_count(8)
        await page.get_by_role('button', name='Remove file-0.txt', exact=True).click()
        await page.unroute('**/api/upload?name=preview-feedback*')
        await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
        await expect(page.locator('.pm-workspace')).to_be_hidden()
        await expect(page.locator('#attachments .attachment')).to_have_count(8)
        assert 'Keep this existing draft\n\nPreview feedback:' in await page.locator('#input').input_value()
        assert len(prompts) == before
    finally:
        release.set()


@pytest.mark.parametrize('grow_during_upload', [False, True])
async def test_combined_feedback_size_limit_preserves_both_drafts(build, tmp_path, grow_during_upload):
    scripted, page, prompts = await opened(build)
    await import_shot(page, tmp_path)
    await pin(page)
    large = 'x' * 63900
    uploaded, release = asyncio.Event(), asyncio.Event()

    async def delay_upload(route):
        response = await route.fetch()
        uploaded.set()
        await release.wait()
        await route.fulfill(response=response)

    if grow_during_upload:
        await page.route('**/api/upload?name=preview-feedback*', delay_upload)
    else:
        await page.locator('#input').fill(large)
    before = len(prompts)
    try:
        await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
        if grow_during_upload:
            await asyncio.wait_for(uploaded.wait(), 5)
            await page.locator('#input').fill(large)
            release.set()
        await expect(page.locator('.pm-status')).to_contain_text('exceed 64,000 characters')
        await expect(page.locator('#input')).to_have_value(large)
        await expect(page.get_by_role('textbox', name='Note 1', exact=True)).to_have_value('Make this heading larger')
        await expect(page.locator('#attachments .attachment')).to_have_count(0)
        assert len(prompts) == before
        if not grow_during_upload:
            assert not (scripted.ws / 'uploads').exists()
        await page.locator('#input').fill('Shorter draft')
        await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
        await expect(page.locator('#attachments .attachment')).to_have_count(1)
        assert 'Shorter draft\n\nPreview feedback:' in await page.locator('#input').input_value()
    finally:
        release.set()


async def test_stale_version_keeps_feedback_and_does_not_upload(build, tmp_path):
    scripted, page, prompts = await opened(build)
    await import_shot(page, tmp_path)
    await pin(page)
    await scripted.turn('Change it', [('write_file', {'path': 'page.html', 'content': COFFEE.replace('Beans &amp; Steam', 'New title')})])
    await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
    await expect(page.locator('.pm-status')).to_contain_text('preview or conversation changed')
    await expect(page.locator('.pm-note-row')).to_have_count(1)
    assert not (scripted.ws / 'uploads').exists()


async def test_keyboard_note_and_mobile_layout(build, tmp_path):
    _, page, _ = await opened(build)
    await import_shot(page, tmp_path)
    area = page.locator('.pm-picture svg')
    await area.focus()
    await page.keyboard.press('ArrowRight')
    await page.keyboard.press('Enter')
    await expect(page.get_by_role('textbox', name='Note 1', exact=True)).to_be_focused()
    await page.get_by_role('textbox', name='Note 1', exact=True).fill('Keyboard note')
    await page.screenshot(path='/tmp/dream324-preview-markup-desktop.png')
    await page.set_viewport_size({'width': 390, 'height': 844})
    await page.screenshot(path='/tmp/dream324-preview-markup-mobile.png')
    await expect(page.get_by_role('button', name='Add feedback to chat', exact=True)).to_be_visible()
    assert await page.locator('.pm-workspace').evaluate('(el) => el.scrollWidth <= el.clientWidth + 1')
    action = await page.locator('.pm-add').bounding_box()
    pane = await page.locator('.pm-workspace').bounding_box()
    assert action['y'] + action['height'] <= pane['y'] + pane['height'] + 1


async def test_native_capture_ignores_stale_id_and_handles_error_without_notes_loss(build):
    _, page, _ = await opened(build)
    await page.evaluate('window.DreamPreviewMarkup.nativeReady()')
    await (await bar_action(page, '#preview-markup')).click()
    pending = await page.evaluate('window.DreamPreviewMarkup.captureRequest()')
    assert pending['identity']['key'] == 'file:page.html'
    await page.evaluate('(r) => window.DreamPreviewMarkup.captureResult({...r,id:"wrong-id",error:"forged"})', pending)
    assert await page.evaluate('window.DreamPreviewMarkup.captureRequest().id') == pending['id']
    geometry = await page.locator('#artbody').evaluate('(el) => {const r=el.getBoundingClientRect();return {rect:{x:r.x,y:r.y,width:r.width,height:r.height},viewport:{width:innerWidth,height:innerHeight}}}')
    await page.evaluate('(r) => window.DreamPreviewMarkup.captureResult(r)', {**pending, **geometry, 'error': 'Capture unavailable'})
    await expect(page.locator('.pm-status')).to_have_text('Capture unavailable')
    await page.get_by_role('textbox', name='Overall preview feedback').fill('Text feedback still works')
    await page.get_by_role('button', name='Add feedback to chat', exact=True).click()
    await expect(page.locator('#input')).to_have_value(__import__('re').compile('.*Text feedback still works', __import__('re').S))
    await expect(page.locator('#attachments .attachment')).to_have_count(0)
