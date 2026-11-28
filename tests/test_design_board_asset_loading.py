"""Synthetic, model-free asset-picker fan-out and object-URL lifetime guard.

Run with DREAM_ASSET_PROFILE_ONLY=1 to record the unfixed baseline without
enforcing the bounded-loading acceptance checks. No timing threshold is used.
"""
import asyncio
import hashlib
import io
import json
import os
from pathlib import Path

from PIL import Image
import pytest
from playwright.async_api import expect

from dream import config
from dream.gui.design_board import DesignBoardStore
from dream.gui.design_board_files import BoardFileStore
from test_chat_artifact_panel import build as _build

build = _build


@pytest.mark.parametrize('repetition', range(3))
async def test_asset_picker_bounds_requests_and_releases_urls(build, tmp_path, monkeypatch, repetition):
    scripted, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await page.set_viewport_size({'width': 1100, 'height': 800})
    store = DesignBoardStore(scripted.ws)
    store.create('blank', 0)
    assets = []
    for index in range(32):
        stream = io.BytesIO()
        Image.new('RGB', (1024, 768), (index * 7, index * 5, index * 3)).save(stream, 'PNG')
        assets.append((stream.getvalue(), 'image/png', 1024, 768))
    BoardFileStore(scripted.ws).put_many(assets)
    await page.evaluate(r'''() => {
      const m=window.__assetMetrics={started:[],active:0,peak:0,live:[],created:0,
        revoked:0,longTasks:[],frames:[],begin:performance.now()};
      const originalFetch=window.fetch.bind(window);
      window.fetch=async(...args)=>{
        if(!/\/api\/design-board\/assets\/[a-f0-9]{64}/.test(String(args[0])))
          return originalFetch(...args);
        m.started.push(String(args[0])); m.active++; m.peak=Math.max(m.peak,m.active);
        try{return await originalFetch(...args);}finally{m.active--;}
      };
      const create=URL.createObjectURL.bind(URL),revoke=URL.revokeObjectURL.bind(URL);
      URL.createObjectURL=(blob)=>{const url=create(blob);m.created++;m.live.push(url);return url;};
      URL.revokeObjectURL=(url)=>{m.revoked++;m.live=m.live.filter(v=>v!==url);revoke(url);};
      if(PerformanceObserver.supportedEntryTypes.includes('longtask'))
        new PerformanceObserver(entries=>m.longTasks.push(...entries.getEntries().map(e=>e.duration)))
          .observe({entryTypes:['longtask']});
      let last=performance.now();function frame(t){m.frames.push(t-last);last=t;
        if(!m.stop)requestAnimationFrame(frame);} requestAnimationFrame(frame);
    }''')
    release = asyncio.Event()

    async def hold_asset(route):
        await release.wait()
        await route.continue_()

    await page.route('**/api/design-board/assets/*', hold_asset)
    await page.evaluate('DreamDesignBoard.open()')
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    original = store.path.read_bytes()
    await page.get_by_role('button', name='More', exact=True).click()
    await page.locator('.db-more-menu').get_by_role('button', name='Asset library', exact=True).click()
    await expect(page.locator('.db-asset-tile')).to_have_count(32)
    # Fixed observation window lets IntersectionObserver callbacks run while
    # responses remain blocked. Bounds below concern counts, never milliseconds.
    await page.wait_for_timeout(150)
    initial = await page.evaluate('''() => {
      const box=document.querySelector('.db-task-dialog').getBoundingClientRect();
      const visible=[...document.querySelectorAll('.db-asset-tile')].filter(n=>{
        const r=n.getBoundingClientRect();return r.bottom>box.top&&r.top<box.bottom;});
      return {started:__assetMetrics.started.length,peak:__assetMetrics.peak,
        visible:visible.length,total:document.querySelectorAll('.db-asset-tile').length};
    }''')
    release.set()
    await page.wait_for_function('''() => [...document.querySelectorAll('.db-asset-tile img')]
      .filter(n=>{const r=n.getBoundingClientRect(),b=document.querySelector('.db-task-dialog').getBoundingClientRect();
        return r.bottom>b.top&&r.top<b.bottom;}).every(n=>n.complete&&n.naturalWidth>0)''')
    await page.wait_for_function('__assetMetrics.active===0')
    loaded = await page.evaluate('({started:__assetMetrics.started.length,live:__assetMetrics.live.length})')
    await page.locator('.db-asset-tile').last.scroll_into_view_if_needed()
    await expect(page.locator('.db-asset-tile img').last).to_have_js_property('complete', True)
    await page.wait_for_function('document.querySelector(".db-asset-tile:last-child img").naturalWidth===1024')
    await page.wait_for_function('__assetMetrics.active===0')
    scrolled = await page.evaluate('({started:__assetMetrics.started.length,live:__assetMetrics.live.length})')
    await page.evaluate('DreamDesignBoard.close()')
    closed = await page.evaluate('''() => {__assetMetrics.stop=true;return {
      live:__assetMetrics.live.length,created:__assetMetrics.created,revoked:__assetMetrics.revoked,
      longTasks:__assetMetrics.longTasks,frames:__assetMetrics.frames,
      durationMs:performance.now()-__assetMetrics.begin,browser:navigator.userAgent};}''')
    report = {'repetition': repetition, 'workload': '32 unique 1024x768 PNGs; 1100x800 viewport; software Chromium',
              'compressedBytes': sum(len(a[0]) for a in assets), 'initial': initial,
              'loaded': loaded, 'scrolled': scrolled, 'closed': closed}
    folder = Path('artifacts/dream362-studio/performance')
    folder.mkdir(parents=True, exist_ok=True)
    label = 'baseline' if os.environ.get('DREAM_ASSET_PROFILE_ONLY') else 'bounded'
    (folder / f'{label}-{repetition}.json').write_text(json.dumps(report, indent=2))
    assert store.path.read_bytes() == original
    assert not prompts and not errors
    assert closed['live'] == 0
    assert closed['created'] == closed['revoked']
    if not os.environ.get('DREAM_ASSET_PROFILE_ONLY'):
        assert initial['peak'] <= 4, initial
        assert initial['started'] < initial['total'], initial
        assert loaded['started'] < initial['total'], loaded


@pytest.mark.parametrize('boundary', ['close', 'workspace-reset'])
async def test_inflight_asset_cannot_recreate_url_after_view_lifetime(build, tmp_path, monkeypatch, boundary):
    scripted, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    store = DesignBoardStore(scripted.ws)
    store.create('blank', 0)
    stream = io.BytesIO()
    Image.new('RGB', (1024, 768), 'purple').save(stream, 'PNG')
    BoardFileStore(scripted.ws).put_many([(stream.getvalue(), 'image/png', 1024, 768)])
    release, requested = asyncio.Event(), asyncio.Event()

    async def hold_asset(route):
        requested.set()
        await release.wait()
        await route.continue_()

    await page.route('**/api/design-board/assets/*', hold_asset)
    await page.evaluate('''() => {
      window.__createdAssets=[];const original=URL.createObjectURL.bind(URL);
      URL.createObjectURL=blob=>{const url=original(blob);__createdAssets.push(url);return url;};
      window.__assetSettled=false;const originalFetch=window.fetch.bind(window);
      window.fetch=async(...args)=>{if(!String(args[0]).includes('/api/design-board/assets/'))
        return originalFetch(...args);
        try{return await originalFetch(...args);}finally{window.__assetSettled=true;}};
    }''')
    await page.evaluate('DreamDesignBoard.open()')
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    original = store.path.read_bytes()
    await page.get_by_role('button', name='More', exact=True).click()
    await page.locator('.db-more-menu').get_by_role('button', name='Asset library', exact=True).click()
    await asyncio.wait_for(requested.wait(), 5)
    if boundary == 'close':
        await page.evaluate('DreamDesignBoard.close()')
    else:
        await page.evaluate('window.dispatchEvent(new CustomEvent("dream:project-reset"))')
    release.set()
    await page.wait_for_function('__assetSettled')
    # Flush response/blob promise continuations and one render opportunity.
    await page.evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
    assert await page.evaluate('__createdAssets') == []
    assert store.path.read_bytes() == original
    assert not prompts and not errors


async def test_canvas_images_share_request_limit_and_all_eventually_paint(build, tmp_path, monkeypatch):
    scripted, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    store = DesignBoardStore(scripted.ws)
    board = store.create('blank', 0)['board']
    assets, nodes = [], []
    for index in range(32):
        stream = io.BytesIO()
        Image.new('RGB', (1024, 768), (index * 7, index * 5, index * 3)).save(stream, 'PNG')
        data = stream.getvalue()
        assets.append((data, 'image/png', 1024, 768))
        nodes.append({'id': f'canvas-image-{index}', 'type': 'image', 'name': f'Image {index}',
                      'locked': False, 'style': {'width': 64, 'height': 48},
                      'image': {'asset_id': hashlib.sha256(data).hexdigest(), 'alt': f'Image {index}', 'fit': 'contain'}})
    BoardFileStore(scripted.ws).put_many(assets)
    board['artboards'][0]['children'] = nodes
    store.save(board, board['revision'])
    original = store.path.read_bytes()
    release = asyncio.Event()

    async def hold_asset(route):
        await release.wait()
        await route.continue_()

    await page.route('**/api/design-board/assets/*', hold_asset)
    await page.evaluate('''() => {
      window.__canvasLoads={active:0,peak:0,started:0};const original=fetch.bind(window);
      window.fetch=async(...args)=>{if(!String(args[0]).includes('/api/design-board/assets/'))
        return original(...args);const m=__canvasLoads;m.started++;m.active++;
        m.peak=Math.max(m.peak,m.active);try{return await original(...args);}finally{m.active--;}};
    }''')
    await page.evaluate('DreamDesignBoard.open()')
    await expect(page.locator('.db-image img')).to_have_count(32)
    await page.wait_for_timeout(150)
    initial = await page.evaluate('({...__canvasLoads})')
    release.set()
    await page.wait_for_function('''() => [...document.querySelectorAll('.db-image img')]
      .every(img=>img.complete&&img.naturalWidth===1024)''')
    final = await page.evaluate('({...__canvasLoads})')
    assert initial['started'] == 4 and initial['peak'] == 4, initial
    assert final['started'] == 32 and final['peak'] <= 4, final
    assert store.path.read_bytes() == original
    assert not prompts and not errors
