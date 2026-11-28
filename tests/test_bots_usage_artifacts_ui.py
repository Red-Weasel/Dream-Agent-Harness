"""Observed usage and real temporary output artifacts through private browser fixtures."""
import asyncio
import io
from pathlib import Path

from PIL import Image
from playwright.async_api import expect
from test_bots_host import setup
from test_bots_live import live
from test_bots_look import browser, open_page


def usage_fixture(bot_id):
    tokens = {'requests': 3, 'input_tokens': 120, 'output_tokens': None,
              'cache_read_tokens': 0, 'cache_creation_tokens': None,
              'input_reported_requests': 2, 'input_missing_requests': 1, 'input_partial_requests': 1,
              'output_reported_requests': 0, 'output_missing_requests': 3}
    return {'scope':'observed_request_usage','retention':{'max_runs':10000,'pruned_runs':2},
            'totals':{'runs':2,'statuses':{'completed':1,'interrupted':1},'tokens':tokens,'unknown_runs':1},
            'groups':[{'bot_id':bot_id,'provider':'claude','model':'fixture-model','runs':2,'tokens':tokens}],
            'recent':[{'run_id':'fixture','bot_id':bot_id,'provider':'claude','model':'fixture-model',
                       'status':'interrupted','started_at':'2026-10-16T12:00:00Z','tokens':tokens}]}


async def test_usage_reports_unknown_partial_refresh_errors_and_no_snapshot_refetch(live):
    page = live
    bot = page.setup.store.create('Usage fixture','','claude')
    page.push()
    payload = usage_fixture(bot.id)
    page.setup.server.usage_provider = lambda: payload
    calls = []
    failed = False
    async def usage(route):
        calls.append(route.request.headers)
        if failed:await route.fulfill(status=503,json={'error':'Fixture unavailable'})
        else:await route.fallback()
    await page.route('**/api/usage',usage)
    await page.evaluate("DreamBots.act('prefs',{view:'usage'})")
    view = page.get_by_role('region',name='Observed usage')
    await expect(view.get_by_text('2 observed runs',exact=True)).to_be_visible()
    await expect(view.get_by_text('2 reported · 1 missing · 1 partial',exact=True)).to_have_count(2)
    await expect(view.locator('dd').first).to_have_text('120')
    await expect(view.locator('dd').nth(1)).to_have_text('Unknown')
    await expect(view.locator('dd').nth(2)).to_have_text('0')
    assert calls[0]['x-dream-token'] == page.setup.server.token
    for _ in range(4):page.push()
    await page.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
    assert len(calls) == 1
    for width,height in [(1440,900),(390,844)]:
        await page.set_viewport_size({'width':width,'height':height})
        await page.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
        assert await page.locator('.bt-dialog-body').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
        await page.screenshot(path=f'/tmp/dream308-usage-{width}.png')
    failed = True
    await view.get_by_role('button',name='Refresh usage').click()
    await expect(view.get_by_role('alert')).to_contain_text('Fixture unavailable')
    await expect(view.get_by_text('2 observed runs',exact=True)).to_be_visible()
    failed = False
    payload['totals']['runs'] = 3
    await view.get_by_role('button',name='Refresh usage').click()
    await expect(view.get_by_text('3 observed runs',exact=True)).to_be_visible()
    await page.get_by_role('button',name='General',exact=True).click()
    await page.get_by_role('button',name='Usage',exact=True).click()
    await expect(view.get_by_text('3 observed runs',exact=True)).to_be_visible()
    assert len(calls) == 4


async def artifact_files(page):
    store = page.setup.store
    a = store.create('Writer','','claude'); b = store.create('Artist','','grok')
    (a.work()/'report.html').write_text('<h1>Local report</h1><script>parent.badArtifact=true</script><img src="https://blocked.invalid/pixel">')
    (a.work()/'notes.md').write_text('Output notes')
    (a.work()/'paper.pdf').write_bytes(b'%PDF-fixture')
    image = io.BytesIO();Image.new('RGB',(4,4),'blue').save(image,format='PNG')
    (b.work()/'picture.png').write_bytes(image.getvalue())
    store.add_file(a,'reference.txt',b'Private reference')
    page.setup.server.resources_store = store
    page.push()
    return a,b,image.getvalue()


async def test_artifacts_filter_preview_download_refresh_and_responsive(live,tmp_path):
    page = live
    a,b,png = await artifact_files(page)
    calls=[]
    page.on('request',lambda req:calls.append(req.url) if '/api/artifacts' in req.url else None)
    await page.locator('[data-key="side:artifacts"]').click()
    view=page.get_by_role('dialog',name='All bot artifacts',exact=True)
    await expect(view.locator('.bt-artifact-item')).to_have_count(4)
    assert await view.get_by_text('reference.txt',exact=True).count() == 0
    await view.get_by_role('button',name='List',exact=True).click()
    await expect(view.locator('.bt-artifact-items')).to_have_attribute('data-layout','list')
    await view.get_by_role('combobox',name='Filter by bot').select_option(b.id)
    await expect(view.locator('.bt-artifact-item')).to_have_count(1)
    await view.get_by_role('button',name='Preview picture.png').click()
    preview=page.get_by_role('dialog',name='picture.png',exact=True)
    await expect(preview.locator('img')).to_have_attribute('src',__import__('re').compile('^blob:'))
    async with page.expect_download() as transfer:
        await preview.get_by_role('button',name='Download',exact=True).click()
    download=await transfer.value
    target=tmp_path/'download.png';await download.save_as(target)
    assert target.read_bytes() == png
    await preview.press('Escape')
    await view.get_by_role('combobox',name='Filter by bot').select_option('')
    filetype=await view.locator('.bt-artifact-item').filter(has_text='picture.png').evaluate("n=>n.querySelectorAll('p')[2].textContent.split(' · ')[0]")
    await view.get_by_role('combobox',name='Filter by file type').select_option(filetype)
    await expect(view.locator('.bt-artifact-item')).to_have_count(1)
    await view.get_by_role('combobox',name='Filter by file type').select_option('')
    await view.get_by_role('searchbox',name='Search artifacts').fill('report')
    await expect(view.locator('.bt-artifact-item')).to_have_count(1)
    await view.get_by_role('button',name='Preview report.html').click()
    preview=page.get_by_role('dialog',name='report.html',exact=True)
    await expect(preview.locator('iframe')).to_have_attribute('sandbox','')
    await expect(preview.frame_locator('iframe').get_by_role('heading',name='Local report')).to_be_visible()
    assert not await page.evaluate('!!window.badArtifact')
    await preview.press('Escape')
    await view.get_by_role('searchbox',name='Search artifacts').press('Escape')
    await expect(view).to_be_visible()
    await expect(view.locator('.bt-artifact-item')).to_have_count(4)
    for _ in range(4):page.push()
    await page.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
    assert len(calls) == 1
    await view.get_by_role('button',name='Grid',exact=True).click()
    for width,height in [(1440,900),(390,844)]:
        await page.set_viewport_size({'width':width,'height':height})
        await page.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
        assert await view.evaluate('n=>n.scrollWidth<=n.clientWidth+1')
        await page.screenshot(path=f'/tmp/dream308-artifacts-{width}.png')
    (a.work()/'notes.md').unlink()
    await view.get_by_role('button',name='Refresh artifacts').click()
    await expect(view.locator('.bt-artifact-item')).to_have_count(3)
    await view.get_by_role('searchbox',name='Search artifacts').fill('missing name')
    await expect(view.get_by_text('No artifacts match these filters.',exact=True)).to_be_visible()
    await view.get_by_role('button',name='Back to Bots').click()
    await expect(view).to_have_count(0)
    await expect(page.locator('[data-key="side:artifacts"]')).to_be_focused()


async def test_artifact_load_failure_retry_deleted_file_and_stale_close(live):
    page=live
    a,b,png=await artifact_files(page)
    failed=True
    async def listing(route):
        if failed:await route.fulfill(status=503,json={'error':'Fixture list unavailable'})
        else:await route.fallback()
    await page.route('**/api/artifacts',listing)
    await page.locator('[data-key="side:artifacts"]').click()
    view=page.get_by_role('dialog',name='All bot artifacts',exact=True)
    await expect(view.get_by_role('alert')).to_contain_text('Fixture list unavailable')
    failed=False
    await view.get_by_role('button',name='Retry artifacts').click()
    await expect(view.locator('.bt-artifact-item')).to_have_count(4)
    (a.work()/'notes.md').unlink()
    await view.get_by_role('button',name='Preview notes.md').click()
    preview=page.get_by_role('dialog',name='notes.md',exact=True)
    await expect(preview.get_by_role('alert')).to_be_visible()
    await preview.press('Escape')
    held=asyncio.Event();started=asyncio.Event()
    async def slow(route):
        started.set();await held.wait();await route.fulfill(json={'artifacts':[],'problems':[],'truncated':False})
    await page.route('**/api/artifacts',slow)
    await view.get_by_role('button',name='Refresh artifacts').click()
    await started.wait()
    await expect(view.get_by_role('status')).to_have_text('Loading artifacts…')
    await view.get_by_role('button',name='Back to Bots').click()
    held.set()
    await page.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
    await expect(page.get_by_role('dialog',name='All bot artifacts',exact=True)).to_have_count(0)


async def test_sample_usage_is_truthful_without_fake_records(browser):
    page=await open_page(browser,'?prefs=usage')
    await expect(page.get_by_text('Sample conversations are not measured.',exact=False)).to_be_visible()
    await page.get_by_role('button',name='Close settings').click()
    await expect(page.locator('[data-key="side:artifacts"]')).to_be_disabled()
    assert not page.trouble


async def test_artifact_empty_unsafe_filename_download_failure_and_static_preview_network(live):
    page=live
    await page.locator('[data-key="side:artifacts"]').click()
    view=page.get_by_role('dialog',name='All bot artifacts',exact=True)
    await expect(view.get_by_text('No output artifacts yet.',exact=False)).to_be_visible()
    bot=page.setup.store.create('Files','','claude')
    unsafe='notes <img onerror=alert(1)>.md'
    (bot.work()/unsafe).write_text('Plain note')
    (bot.work()/'report.html').write_text('<h1>Offline report</h1><script>parent.badArtifact=true</script><img src="https://blocked.invalid/pixel"><form action="https://blocked.invalid/post"><button>Submit</button></form>')
    external=[]
    async def reject(route):
        external.append(route.request.url);await route.abort()
    await page.route('https://blocked.invalid/**',reject)
    page.push()
    await view.get_by_role('button',name='Refresh artifacts').click()
    await expect(view.get_by_role('heading',name=unsafe,exact=True)).to_be_visible()
    assert await view.locator('img,script').count() == 0
    await view.get_by_role('button',name='Preview report.html').click()
    preview=page.get_by_role('dialog',name='report.html',exact=True)
    await expect(preview.frame_locator('iframe').get_by_role('heading',name='Offline report')).to_be_visible()
    assert not await page.evaluate('!!window.badArtifact')
    assert external == []
    await preview.press('Escape')
    (bot.work()/unsafe).unlink()
    item=view.locator('.bt-artifact-item').filter(has=page.get_by_role('heading',name=unsafe,exact=True))
    await item.get_by_role('button',name='Download '+unsafe,exact=True).click()
    await expect(item.get_by_role('alert')).to_contain_text('Could not download')


async def test_usage_close_during_loading_never_replaces_new_settings_page(live):
    page=live
    started=asyncio.Event();release=asyncio.Event()
    async def slow(route):
        started.set();await release.wait();await route.fulfill(json=usage_fixture('gone'))
    await page.route('**/api/usage',slow)
    await page.evaluate("DreamBots.act('prefs',{view:'usage'})")
    await started.wait()
    await expect(page.get_by_role('status').filter(has_text='Loading usage')).to_be_visible()
    await page.get_by_role('button',name='General',exact=True).click()
    release.set()
    await page.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
    await expect(page.get_by_role('heading',name='General',exact=True)).to_be_visible()
    await expect(page.get_by_role('region',name='Observed usage')).to_have_count(0)


async def test_artifact_text_audio_and_unsupported_document_previews(live):
    import wave
    page=live
    bot=page.setup.store.create('Media fixture','','claude')
    (bot.work()/'notes.md').write_text('Read this output')
    (bot.work()/'paper.pdf').write_bytes(b'%PDF-fixture')
    with wave.open(str(bot.work()/'tone.wav'),'wb') as audio:
        audio.setnchannels(1);audio.setsampwidth(2);audio.setframerate(8000);audio.writeframes(b'\x00\x00'*800)
    page.push()
    await page.locator('[data-key="side:artifacts"]').click()
    view=page.get_by_role('dialog',name='All bot artifacts',exact=True)
    await expect(view.locator('.bt-artifact-item')).to_have_count(3)
    await view.get_by_role('button',name='Preview notes.md').click()
    preview=page.get_by_role('dialog',name='notes.md',exact=True)
    await expect(preview.locator('pre')).to_have_text('Read this output')
    await preview.press('Escape')
    await view.get_by_role('button',name='Preview paper.pdf').click()
    preview=page.get_by_role('dialog',name='paper.pdf',exact=True)
    await expect(preview.get_by_text('This file has no preview.',exact=False)).to_be_visible()
    await expect(preview.get_by_role('button',name='Download',exact=True)).to_be_enabled()
    await preview.press('Escape')
    await view.get_by_role('button',name='Preview tone.wav').click()
    preview=page.get_by_role('dialog',name='tone.wav',exact=True)
    await expect(preview.locator('audio')).to_have_attribute('src',__import__('re').compile('^blob:'))
    await page.wait_for_function("document.querySelector('audio')?.readyState >= 1")
    assert await preview.locator('audio').evaluate('n=>n.duration') == 0.1
    await preview.press('Escape')
    await expect(page.locator('audio')).to_have_count(0)
