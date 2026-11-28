"""Comparison in the shipped Chat, actual HTTP stores, no provider or engine."""
import asyncio
import io
import re
import socket
from pathlib import Path

from PIL import Image
import uvicorn
from playwright.async_api import async_playwright, expect

from dream import config
from dream.gui.design_board import DesignBoardStore
from dream.gui.design_board_files import BoardFileStore
from scripts.preview_design_board import create_app
from test_chat_artifact_panel import build as _build
from test_design_board_integration import board_home

build = _build
SHOTS = Path('artifacts/dream381-compare-integration')
HTML = '''<!doctype html><html><head><style>
body{margin:0;width:400px;height:300px;background:#fff}
.title{position:absolute;box-sizing:border-box;left:44px;top:24px;width:120px;height:40px;
font:400 24px/28px Arial;color:#141414}
</style></head><body><div class="title" data-dream-node-id="comparison-title">Welcome</div></body></html>'''


async def setup(build, tmp_path, monkeypatch):
    scripted, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    store = DesignBoardStore(scripted.ws)
    board = store.create('blank', 0)['board']
    artboard = board['artboards'][0]
    artboard.update(width=400, height=300, layout='free', background='#ffffff', children=[{
        'id': 'comparison-title', 'type': 'text', 'name': 'Welcome heading', 'text': 'Welcome',
        'locked': False, 'style': {'fontFamily': 'Arial', 'fontSize': 20, 'color': '#141414'},
        'frame': {'x': 24, 'y': 24, 'width': 120, 'height': 40}}])
    store.save(board, 1)
    await board_home(page)
    layer = page.locator('[data-layer-id="comparison-title"]')
    if not await layer.is_visible():
        await page.locator('#design-board').get_by_role('button', name='Layers', exact=True).click()
    await layer.click()
    await page.locator('#design-board').get_by_role('button', name='More', exact=True).click()
    await page.get_by_role('button', name='Compare implementation', exact=True).click()
    await expect(page.locator('.dbc-status')).to_have_text('Choose an implementation to compare.')
    return scripted, page, prompts, errors, store


async def upload_html(page, text=HTML):
    await page.get_by_label('Implementation evidence', exact=True).select_option('html')
    await page.get_by_label('Implementation file', exact=True).set_input_files({
        'name': 'implementation.html', 'mimeType': 'text/html', 'buffer': text.encode()})
    await page.get_by_role('button', name='Compare implementation', exact=True).click()
    await expect(page.locator('.dbc-status')).to_contain_text('Comparison ready', timeout=15000)


async def upload_image(page):
    data = io.BytesIO()
    Image.new('RGB', (400, 300), (20, 10, 30)).save(data, format='PNG')
    await page.get_by_label('Implementation evidence', exact=True).select_option('image')
    await page.get_by_label('Implementation file', exact=True).set_input_files({
        'name': 'app.png', 'mimeType': 'image/png', 'buffer': data.getvalue()})
    await page.get_by_role('button', name='Compare implementation', exact=True).click()
    await expect(page.locator('.dbc-status')).to_contain_text('Comparison ready', timeout=15000)
    await page.get_by_label('Comparison notes', exact=True).fill('Match this screen to the saved heading.')


async def test_real_html_prepare_measure_and_chat_draft(build, tmp_path, monkeypatch):
    _, page, prompts, errors, store = await setup(build, tmp_path, monkeypatch)
    before = store.state()
    await upload_html(page)
    await expect(page.locator('.dbc-summary')).to_contain_text('1/1 layers matched')
    await expect(page.locator('.dbc-findings')).to_contain_text('Welcome heading')
    await expect(page.locator('.dbc-findings')).to_contain_text('fontSize')
    await page.get_by_label('Design layer for note', exact=True).select_option('comparison-title')
    await page.get_by_label('Layer review note', exact=True).fill('Restore the saved heading size.')
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'shipped-html.png'))
    await page.evaluate("document.getElementById('input').value='Existing draft'")
    await page.get_by_role('button', name='Add findings to Chat', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    await expect(page.locator('#input')).to_have_value(re.compile(r'Existing draft\n\n.*Restore the saved heading size', re.S))
    assert store.state() == before
    assert prompts == [] and errors == []
    assert await page.locator('#input').evaluate('(n)=>document.activeElement===n')


async def test_hostile_html_real_prepare_never_runs_or_reaches_network(build, tmp_path, monkeypatch):
    _, page, prompts, errors, store = await setup(build, tmp_path, monkeypatch)
    before, escaped = store.state(), []
    await page.route('https://evil.example/**', lambda route: (escaped.append(route.request.url), route.abort())[-1])
    hostile = HTML.replace('</body>', '''<script>parent.__compare_escape=1;fetch('https://evil.example/script')</script>
        <img src="https://evil.example/img" onerror="parent.__compare_escape=2">
        <iframe src="https://evil.example/frame"></iframe></body>''')
    await upload_html(page, hostile)
    frame = page.locator('.dbc-canvas iframe')
    assert await frame.get_attribute('sandbox') == 'allow-scripts'
    assert not await page.evaluate('Boolean(window.__compare_escape)')
    assert escaped == [] and prompts == [] and errors == []
    assert store.state() == before
    assert 'evil.example' not in await frame.get_attribute('srcdoc')


async def test_screenshot_stages_normalized_attachment_and_notes_without_send(build, tmp_path, monkeypatch):
    scripted, page, prompts, errors, store = await setup(build, tmp_path, monkeypatch)
    before = store.state()
    await upload_image(page)
    await expect(page.locator('.dbc-summary')).to_contain_text('no automatic layout or typography measurements')
    await page.get_by_role('button', name='Add findings to Chat', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    await expect(page.locator('#input')).to_have_value(re.compile(r'.*Match this screen', re.S))
    assert await page.evaluate('draftAttachments.ids().length') == 1
    assert await page.evaluate('draftAttachments.ready()')
    record = next(iter(scripted.srv._uploads.values()))
    assert record['workspace'] == str(scripted.ws)
    with Image.open(scripted.ws / record['path']) as image:
        assert image.format == 'PNG' and image.size == (400, 300)
    assert store.state() == before
    assert prompts == [] and errors == []


async def test_board_saved_during_upload_keeps_notes_and_never_adopts_stale_evidence(build, tmp_path, monkeypatch):
    _, page, prompts, errors, store = await setup(build, tmp_path, monkeypatch)
    await upload_image(page)
    waiting, release = asyncio.Event(), asyncio.Event()

    async def hold(route):
        waiting.set()
        await release.wait()
        await route.continue_()

    await page.route('**/api/upload?*', hold)
    try:
        await page.get_by_role('button', name='Add findings to Chat', exact=True).click()
        await asyncio.wait_for(waiting.wait(), 5)
        board = store.state()['board']
        board['title'] = 'Another editor saved this revision'
        store.save(board, board['revision'])
        release.set()
        await expect(page.locator('.db-task-error')).to_contain_text('design changed', timeout=15000)
        await expect(page.get_by_label('Comparison notes', exact=True)).to_have_value('Match this screen to the saved heading.')
        assert await page.evaluate('draftAttachments.ids().length') == 0
        await expect(page.locator('#input')).to_have_value('')
        assert prompts == [] and errors == []
    finally:
        release.set()


async def test_reference_waits_for_real_image_and_crop_before_snapshot(build, tmp_path, monkeypatch):
    scripted, page, prompts, errors, store = await setup(build, tmp_path, monkeypatch)
    await page.get_by_role('button', name='Close panel', exact=True).click()
    data = io.BytesIO()
    Image.new('RGB', (40, 20), '#9955cc').save(data, format='PNG')
    node = BoardFileStore(scripted.ws).import_file(data.getvalue(), 'sample.png')['document']['artboards'][0]['children'][0]
    node['image']['crop'] = {'x': 0, 'y': 0, 'width': .5, 'height': .5}
    node['frame'] = {'x': 24, 'y': 100, 'width': 80, 'height': 40}
    board = store.state()['board']
    board['artboards'][0]['children'].append(node)
    store.save(board, board['revision'])
    waiting, release = asyncio.Event(), asyncio.Event()

    async def hold(route):
        waiting.set()
        await release.wait()
        await route.continue_()

    await page.route('**/api/design-board/assets/*?*', hold)
    try:
        await page.evaluate('DreamDesignBoard.reload()')
        await asyncio.wait_for(waiting.wait(), 5)
        await page.locator('[data-layer-id="comparison-title"]').click()
        await page.locator('#design-board').get_by_role('button', name='More', exact=True).click()
        await page.get_by_role('button', name='Compare implementation', exact=True).click()
        await expect(page.locator('.db-status')).to_contain_text('finish loading')
        await expect(page.locator('.db-task-dialog')).to_have_count(0)
        release.set()
        await expect(page.locator('.db-surface .db-image-content > svg')).to_have_count(1)
        await page.locator('#design-board').get_by_role('button', name='More', exact=True).click()
        await page.get_by_role('button', name='Compare implementation', exact=True).click()
        await expect(page.locator('.dbc-status')).to_have_text('Choose an implementation to compare.')
        await expect(page.locator('.dbc-panes .db-image-content svg image')).to_have_count(1)
        assert prompts == [] and errors == []
    finally:
        release.set()


async def test_isolated_preview_comparison_under_real_header_csp(tmp_path):
    app = create_app(tmp_path / 'isolated-preview')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(.01)
            async with async_playwright() as p:
                browser = await p.chromium.launch(args=['--disable-gpu'])
                try:
                    page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    response = await page.goto(f'http://127.0.0.1:{listener.getsockname()[1]}/dream?companion=1')
                    assert "frame-src about:" in response.headers['content-security-policy']
                    await expect(page.locator('#send')).to_be_disabled()
                    await page.locator('#design-board').get_by_role('button', name='Expand board', exact=True).click()
                    await page.locator('[data-layer-id="agent-1-title"]').click()
                    await page.locator('#design-board').get_by_role('button', name='More', exact=True).click()
                    await page.get_by_role('button', name='Compare implementation', exact=True).click()
                    await expect(page.locator('.dbc-status')).to_have_text('Choose an implementation to compare.')
                    await upload_html(page, HTML.replace('comparison-title', 'agent-1-title'))
                    await expect(page.locator('.dbc-summary')).to_contain_text('layers matched')
                    assert await page.locator('.dbc-canvas iframe').get_attribute('sandbox') == 'allow-scripts'
                    SHOTS.mkdir(parents=True, exist_ok=True)
                    await page.screenshot(path=str(SHOTS / 'isolated-shell-csp.png'))
                    assert errors == []
                finally:
                    await browser.close()
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 10)


async def test_selected_fix_real_chat_and_updated_registered_artifact_recompare(build, tmp_path, monkeypatch):
    scripted, page, prompts, errors = build
    await scripted.turn('Build the private fixture', [('write_file', {'path': 'compare/index.html', 'content': HTML})])
    before_prompts = list(prompts)
    _, page, _, _, store = await setup(build, tmp_path, monkeypatch)
    before = store.state()
    await page.get_by_label('HTML artifact', exact=True).select_option('0')
    await page.get_by_role('button', name='Compare implementation', exact=True).click()
    await expect(page.locator('.dbc-status')).to_contain_text('Comparison ready', timeout=15000)
    await page.locator('.dbc-finding summary').first.click()
    await page.get_by_role('checkbox', name='Fix Welcome heading (comparison-title): x', exact=True).check()
    await page.get_by_role('button', name='Fix selected findings', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    draft = await page.locator('#input').input_value()
    assert '"property":"x"' in draft and '"property":"fontSize"' not in draft
    assert '"node_id":"comparison-title"' in draft
    assert prompts == before_prompts
    # Actual registered tool output updates the same artifact, without a model.
    fixed = HTML.replace('left:44px', 'left:24px')
    await scripted.turn('Apply the selected fixture fix', [('write_file', {'path': 'compare/index.html', 'content': fixed})])
    after_prompts = list(prompts)
    await page.evaluate('DreamDesignBoard.open({docked:false})')
    await expect(page.locator('[data-layer-id="comparison-title"]')).to_be_visible()
    await page.locator('[data-layer-id="comparison-title"]').click()
    await page.locator('#design-board').get_by_role('button', name='More', exact=True).click()
    await page.get_by_role('button', name='Compare implementation', exact=True).click()
    await expect(page.locator('.dbc-followup')).to_be_visible()
    await page.get_by_role('button', name='Recompare current artifact', exact=True).click()
    await expect(page.locator('.dbc-progress-summary')).to_contain_text('1/1 requested properties now within tolerance', timeout=15000)
    await expect(page.locator('.dbc-progress-summary')).to_contain_text('Source digest changed')
    await expect(page.locator('.dbc-changes')).to_contain_text('44')
    assert await page.locator('#input').input_value() == draft
    assert store.state() == before and prompts == after_prompts and errors == []
    await page.locator('.dbc-changes').scroll_into_view_if_needed()
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'selected-fix-real-recompare.png'))
