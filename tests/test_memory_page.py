"""The Memory page and project memory (owner request, DREAM-083)."""
import asyncio
import httpx
import pytest
from playwright.async_api import async_playwright, expect

from dream import config
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.memory import project as project_memory
from dream.memory import longterm

pytestmark = pytest.mark.asyncio


@pytest.fixture
def mem(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(config, "MEMORY_DIR", root)
    monkeypatch.setattr(config, "MEMORY_INDEX_FILE", root / "MEMORY.md")
    (root / "user-prefers-plain-english.md").write_text(
        "---\nname: user-prefers-plain-english\ntitle: Plain English\nkind: semantic\n---\nThe user wants plain English.\n")
    ws = tmp_path / "rocket"
    ws.mkdir()
    project_memory.add_note(ws, "three.js is vendored under vendor/three")
    srv = StudioServer(EventBus(), on_prompt=lambda p: None, session={'workspace': str(ws), 'model': 'fixture'})
    return srv, root, ws


async def test_list_read_save_and_delete(mem):
    srv, root, ws = mem
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app), base_url='http://127.0.0.1',
                                 headers={'X-Dream-Token': srv.token}) as client:
        items = (await client.get('/api/memory')).json()['items']
        scopes = {(i['scope'], i['title']) for i in items}
        assert ('global', 'Plain English') in scopes
        project = next(i for i in items if i['scope'] == 'project')
        assert project['title'] == 'rocket — project notebook' and project['description'] == str(ws.resolve())
        text = (await client.get(f"/api/memory/project/{project['name']}")).json()['text']
        assert 'three.js is vendored' in text
        version = (await client.get("/api/memory/global/user-prefers-plain-english")).json()["version"]
        saved = await client.post('/api/memory/global/user-prefers-plain-english', json={'text': '---\ntitle: Plain English\n---\nShort answers, plain words.\n', 'expected_version': version})
        assert saved.status_code == 200 and 'Short answers' in (root / 'user-prefers-plain-english.md').read_text()
        assert (await client.post('/api/memory/global/..%2Fsecrets', json={'text': 'x'})).status_code in (400, 404)
        assert (await client.post('/api/memory/global/MEMORY', json={'text': 'x'})).status_code == 400
        version = (await client.get(f"/api/memory/project/{project['name']}")).json()["version"]
        gone = await client.post(f"/api/memory/project/{project['name']}", json={'delete': True, 'expected_version': version})
        assert gone.json()['deleted'] and not project_memory.notebook(ws).exists()
        assert (await client.get('/api/memory', headers={'X-Dream-Token': 'wrong'})).status_code == 401


async def test_project_memory_reaches_the_instructions_only_in_its_project(mem, tmp_path):
    _, _, ws = mem
    assert 'three.js is vendored' in project_memory.prompt_section(ws)
    other = tmp_path / "other"
    other.mkdir()
    assert project_memory.prompt_section(other) == ''
    assert project_memory.prompt_section(config.ROOT) == ''


async def test_the_memory_page_opens_edits_and_drafts_a_consolidation(mem, monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    srv, root, _ = mem
    url = await srv.start()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1200, 'height': 800})
            page.set_default_timeout(4000)
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            await page.goto(url.replace('/#', '/?companion=1#'))
            await page.locator('#dream-nav-memory').click()
            await expect(page.locator('#dream-memory-page')).to_be_visible()
            await expect(page.locator('#dream-memory-page .memory-row')).to_have_count(2)
            await page.locator('#dream-memory-page .memory-row button', has_text='Plain English').click()
            editor = page.locator('#dream-memory-page textarea')
            await expect(editor).to_have_value(__import__('re').compile('plain English'))
            await editor.fill('---\ntitle: Plain English\n---\nEdited in the Memory page.\n')
            await page.locator('#dream-memory-page button', has_text='Save').click()
            await expect(page.locator('#dream-memory-page .library-status')).to_contain_text('Saved')
            assert 'Edited in the Memory page' in (root / 'user-prefers-plain-english.md').read_text()
            # Another writer changes the file while this editor remains open.
            (root / 'user-prefers-plain-english.md').write_text('Newer model edit.\n')
            await editor.fill('My unsaved draft.\n')
            await page.locator('#dream-memory-page button', has_text='Save').click()
            await expect(page.locator('#dream-memory-page .library-status')).to_contain_text('Memory changed')
            await expect(editor).to_have_value('My unsaved draft.\n')
            assert (root / 'user-prefers-plain-english.md').read_text() == 'Newer model edit.\n'
            await page.locator('#dream-memory-page .memory-row input').first.check()
            await page.locator('#dream-memory-page button', has_text='Consolidate selected').click()
            await expect(page.locator('#input')).to_have_value(__import__('re').compile('Consolidate these memories'))
            assert errors == []
            await browser.close()
    finally:
        await srv.stop()


async def test_delayed_delete_keeps_new_memory_editor_draft(mem, monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    srv, root, _ = mem
    (root / 'beta.md').write_text('---\ntitle: Beta\n---\nSecond memory.\n')
    response_ready = asyncio.Event()
    release = asyncio.Event()
    url = await srv.start()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1200, 'height': 800})
            page.set_default_timeout(5000)

            async def delay_delete(route):
                if route.request.method == 'POST' and route.request.post_data_json.get('delete'):
                    response = await route.fetch()
                    response_ready.set()
                    await release.wait()
                    await route.fulfill(response=response)
                else:
                    await route.continue_()

            await page.route('**/api/memory/global/user-prefers-plain-english', delay_delete)
            await page.goto(url.replace('/#', '/?companion=1#'))
            await page.locator('#dream-nav-memory').click()
            await page.locator('#dream-memory-page .memory-row button', has_text='Plain English').click()
            page.once('dialog', lambda dialog: dialog.accept())
            await page.locator('#dream-memory-page button', has_text='Delete').click()
            await asyncio.wait_for(response_ready.wait(), timeout=5)
            await page.locator('#dream-memory-page .memory-row button', has_text='Beta').click()
            await expect(page.locator('#dream-memory-page .memory-editor h2')).to_have_text('Beta')
            editor = page.locator('#dream-memory-page textarea')
            await editor.fill('Keep this unsaved Beta draft.\n')
            async with page.expect_response(lambda response: response.url.endswith('/api/memory')):
                release.set()
            await expect(editor).to_have_value('Keep this unsaved Beta draft.\n')
            await expect(page.locator('#dream-memory-page .memory-editor h2')).to_have_text('Beta')
            # The dirty flag must still protect the second editor as well.
            page.once('dialog', lambda dialog: dialog.dismiss())
            await page.locator('#dream-memory-page button', has_text='Back to Memories').click()
            await expect(editor).to_have_value('Keep this unsaved Beta draft.\n')
            assert not (root / 'user-prefers-plain-english.md').exists()
            assert 'Second memory.' in (root / 'beta.md').read_text()
            await browser.close()
    finally:
        release.set()
        await srv.stop()


async def test_memory_editor_refreshes_version_after_index_warning(mem, monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    srv, root, _ = mem
    original = longterm.write_index
    failed = False

    def fail_first_index(**kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError('synthetic index failure')
        return original(**kwargs)

    monkeypatch.setattr(longterm, 'write_index', fail_first_index)
    url = await srv.start()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1200, 'height': 800})
            page.set_default_timeout(5000)
            await page.goto(url.replace('/#', '/?companion=1#'))
            await page.locator('#dream-nav-memory').click()
            await page.locator('#dream-memory-page .memory-row button', has_text='Plain English').click()
            editor = page.locator('#dream-memory-page textarea')
            await editor.fill('First applied edit.\n')
            await page.locator('#dream-memory-page button', has_text='Save').click()
            await expect(page.locator('#dream-memory-page .library-status')).to_contain_text('Memory change applied')
            assert (root / 'user-prefers-plain-english.md').read_text() == 'First applied edit.\n'
            await editor.fill('Second applied edit.\n')
            await page.locator('#dream-memory-page button', has_text='Save').click()
            await expect(page.locator('#dream-memory-page .library-status')).to_contain_text('Saved')
            assert (root / 'user-prefers-plain-english.md').read_text() == 'Second applied edit.\n'
            await browser.close()
    finally:
        await srv.stop()
