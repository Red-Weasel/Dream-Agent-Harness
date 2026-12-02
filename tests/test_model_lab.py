"""Model Lab reads only this workspace; polls sensors separately; diagrams get no Dream origin/token."""
import json
import re

import httpx
import pytest
from playwright.async_api import async_playwright, expect

from dream.gui.bus import EventBus
from dream.gui.model_lab import PREFERRED
from dream.gui.server import StudioServer


@pytest.mark.asyncio
async def test_catalog_scope_errors_and_rebinding(tmp_path):
    root = tmp_path / 'one'
    nested = root / 'another'
    nested.mkdir(parents=True)
    (nested / 'live_status.json').write_text('{')
    (root / 'visible.html').write_text('diagram')
    secret = tmp_path / 'private.html'
    secret.write_text('outside')
    (root / 'link.html').symlink_to(secret)
    (root / '.hidden.html').write_text('hidden')
    canonical = root / PREFERRED
    canonical.parent.mkdir(parents=True)
    canonical.write_text('{"state":"working"}')
    session = {'workspace': str(root)}
    server = StudioServer(EventBus(), session=session)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1') as client:
        url = '/api/model-lab'
        assert (await client.get(url)).status_code == 401
        client.headers['X-Dream-Token'] = server.token
        data = (await client.get(url)).json()
        assert data['source'] == PREFERRED and data['sources'] == [PREFERRED, 'another/live_status.json']
        assert data['run']['data']['state'] == 'working' and data['pages'] == ['visible.html']
        assert (await client.get(url, params={'page': '../private.html'})).status_code == 404
        # A catalog hit is not permission to follow a replacement symlink.
        (root / 'visible.html').unlink()
        (root / 'visible.html').symlink_to(secret)
        assert (await client.get(url, params={'page': 'visible.html'})).status_code == 422
        for invalid in ['{', '[]', '{"value":1e999}', 'x' * (1024**2 + 1)]:
            canonical.write_text(invalid)
            assert 'error' in (await client.get(url)).json()['run']
        canonical.write_text('{"step":0}')
        assert (await client.get(url)).json()['run']['data'] == {'step': 0}
        second = tmp_path / 'two'
        second.mkdir()
        session['workspace'] = str(second)
        rebound = (await client.get(url)).json()
        assert not rebound['sources'] and not rebound['pages']


@pytest.mark.asyncio
async def test_lab_stream_and_isolated_live_diagram(tmp_path, monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    snap = tmp_path / 'live_status.json'
    data = {'title': 'Quantization run', 'recent': ['first'], 'gpus': [
        {'arm': 'Packed', 'device_id': 0, 'current_tensor': 'blk.8', 'vram_gib': 4, 'ppl': 0.875,
         'plan48_pass': 0, 'plan48_done': 1, 'done_tasks': 3, 'total_tasks': 12},
        {'arm': 'Q8 reference', 'device_id': 1, 'vram_gib': 8}]}
    snap.write_text(json.dumps(data))
    (tmp_path / 'view.html').write_text('''<h1>Diagram</h1><output></output><script>
      async function show(){const r=await fetch('live_status.json?t='+Date.now()); if(r.ok)
        document.querySelector('output').textContent=(await r.json()).recent.at(-1);}
      show(); setInterval(show,150);</script>''')
    server = StudioServer(EventBus(), session={'session_id': 'lab', 'workspace': str(tmp_path)}, telemetry=lambda: {
        'gpu': {'ok': True, 'devices': [{'name': 'B70', 'bdf': '04:00.0', 'procs': [{'name': 'trainer', 'pid': 42}]},
                                        {'name': 'B70', 'bdf': '09:00.0', 'vram_total_mib': 32768, 'vram_used_mib': 1024}]}})
    url = await server.start()
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1440, 'height': 900})
            await page.goto(url.replace('/#', '/?companion=1#'))
            await page.locator('#dream-nav-lab').click()
            lab = page.locator('#model-lab')
            await expect(lab.locator('.ml-device')).to_have_count(2)
            await expect(lab).to_contain_text('trainer [42]')
            for expected in ['blk.8', '0/1', '50.0%', '0.875', '3/12']:
                await expect(lab).to_contain_text(expected)
            await lab.locator('#ml-viewer').select_option('view.html')
            viewer = lab.frame_locator('iframe')
            await expect(viewer.locator('output')).to_have_text('first')
            assert await lab.locator('iframe').get_attribute('sandbox') == 'allow-scripts'
            await expect(viewer.locator('meta[http-equiv]')).to_have_attribute('content', re.compile("default-src 'none'"))
            data['recent'].append('second')
            snap.write_text(json.dumps(data))
            await expect(viewer.locator('output')).to_have_text('second', timeout=8000)
            await expect(lab.locator('#ml-log')).to_contain_text('second')
            await page.locator('#dream-nav-home').click()
            await expect(lab).to_be_hidden()
            await expect(lab.locator('iframe')).to_have_count(0)
            await browser.close()
    finally:
        await server.stop()
