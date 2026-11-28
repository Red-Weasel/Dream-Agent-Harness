"""Projects organization and shared sources through the shipped UI, with no inference."""
import asyncio

import pytest
from playwright.async_api import expect
from test_desktop_chat import chat  # noqa: F401


@pytest.fixture
async def projects_page(chat, tmp_path):
    from dream import config
    from dream.memory.store import MemoryStore
    from dream.projects.library import ProjectLibrary
    srv, page, prompts, controls = chat
    library = ProjectLibrary()
    first = tmp_path / 'website'; first.mkdir()
    second = tmp_path / 'garden'; second.mkdir()
    alpha = library.create('Website refresh', str(first), 'Use plain language and accessible interfaces.')
    beta = library.create('Garden notes', str(second), '')
    alpha = library.update(alpha['id'], expected_revision=alpha['revision'], description='A clearer site for the spring launch.')
    store = MemoryStore(config.DB_PATH)
    for ident, title in [('homepage', 'Homepage direction'), ('launch', 'Launch checklist')]:
        store.start_session(ident, title)
        store.add_turn(ident, 'user', 'Plan the website')
        store.add_turn(ident, 'assistant', 'Saved decisions about accessible navigation.')
        store.end_session(ident, 'Review the accessible navigation.')
        library.associate(alpha['id'], ident)
    for index in range(105):
        store.add_turn('homepage', 'assistant', f'History message {index:03d}')
    srv._session_source = {'workspace': str(first), 'session_id': 'chat-test', 'provider': 'test', 'model': 'fixture'}
    def control(payload):
        controls.append(payload)
        if payload.get('action') == 'project_open':
            project = library.get(payload['project_id'])
            return {'project_id': project['id'], 'session': {'session_id': 'opened-fixture', 'workspace': project['workspace']}}
    srv._on_control = control
    errors = []; page.on('pageerror', lambda error: errors.append(str(error)))
    await page.reload()
    await page.locator('#dream-nav-projects').click()
    yield srv, page, library, alpha, beta, prompts, errors
    store.close()


async def open_project(page, name='Website refresh'):
    await page.locator('#dream-projects-page .library-list button').filter(has_text=name).click()
    await expect(page.locator('.project-detail-heading h2')).to_have_text(name)


def conversation_row(page, title):
    return page.locator('.project-conversation-row').filter(has_text=title)


async def options(page, title):
    row = conversation_row(page, title)
    await row.locator('summary').click()
    return row


async def test_managed_project_create_favorite_archive_and_description(chat):
    from dream.projects.library import ProjectLibrary
    _, page, prompts, _ = chat
    await page.locator('#dream-nav-projects').click()
    await page.get_by_role('button', name='New project', exact=True).click()
    await page.get_by_label('Project name', exact=True).fill('New product')
    await page.get_by_label('Description', exact=True).fill('A private place to develop the idea.')
    await expect(page.get_by_label('Create a working folder for me', exact=True)).to_be_checked()
    await expect(page.get_by_label('Workspace folder', exact=True)).to_be_hidden()
    await page.get_by_role('button', name='Save project', exact=True).click()
    await expect(page.locator('.project-detail-heading h2')).to_have_text('New product')
    project = ProjectLibrary().list()[0]
    assert project['description'] == 'A private place to develop the idea.'
    from pathlib import Path
    assert Path(project['workspace']).is_dir()
    await page.locator('.project-detail-heading summary').click()
    await page.get_by_role('button', name='Add to favorites', exact=True).click()
    await expect(page.locator('.project-detail-heading h2')).to_have_text('New product')
    await page.get_by_label('Filter projects', exact=True).select_option('favorite')
    await expect(page.locator('#dream-projects-page .library-list button')).to_have_count(1)
    await page.locator('.project-detail-heading summary').click()
    await page.get_by_role('button', name='Archive project', exact=True).click()
    await expect(page.locator('#dream-projects-page .library-list button')).to_have_count(0)
    await page.get_by_label('Filter projects', exact=True).select_option('archived')
    await expect(page.locator('#dream-projects-page .library-list button')).to_have_count(1)
    assert ProjectLibrary().get(project['id'])['archived'] is True
    assert prompts == []


async def test_conversation_search_pin_rename_archive_move_and_pagination(projects_page):
    _, page, library, alpha, beta, prompts, errors = projects_page
    await open_project(page)
    await page.get_by_label('Search conversations', exact=True).fill('Homepage')
    await expect(page.locator('.project-conversation-row')).to_have_count(1)
    await conversation_row(page, 'Homepage direction').get_by_role('button', name='Open conversation').click()
    await expect(page.locator('.library-conversation')).to_contain_text('History message 104')
    await page.get_by_role('button', name='Load earlier messages').click()
    await expect(page.locator('.library-conversation')).to_contain_text('History message 000')
    await page.get_by_role('button', name='Back to conversations').click()
    row = await options(page, 'Homepage direction')
    await row.get_by_role('button', name='Pin conversation', exact=True).click()
    await expect(page.locator('.project-conversation-row strong').first).to_contain_text('☆ Homepage direction')
    row = await options(page, 'Homepage direction')
    await row.get_by_role('button', name='Rename', exact=True).click()
    await page.get_by_label('Conversation name', exact=True).fill('Homepage decisions')
    await page.get_by_role('button', name='Save name', exact=True).click()
    await expect(page.locator('.project-conversation-row strong').first).to_contain_text('Homepage decisions')
    row = await options(page, 'Homepage decisions')
    await row.get_by_role('button', name='Archive conversation', exact=True).click()
    await expect(conversation_row(page, 'Homepage decisions')).to_have_count(0)
    await page.get_by_label('Show conversations', exact=True).select_option('only')
    await expect(conversation_row(page, 'Homepage decisions')).to_have_count(1)
    row = await options(page, 'Homepage decisions')
    await row.get_by_role('button', name='Move to project', exact=True).click()
    await page.get_by_label('Destination project', exact=True).select_option(beta['id'])
    await page.get_by_role('button', name='Move conversation', exact=True).click()
    await expect(page.locator('#dream-projects-page .library-status')).to_contain_text('Conversation moved')
    assert 'homepage' not in [s['id'] for s in library.sessions(alpha['id'])]
    assert 'homepage' in [s['id'] for s in library.sessions(beta['id'])]
    assert prompts == [] and errors == []


async def test_sources_import_opt_in_and_responsive_project_context(projects_page):
    _, page, _, alpha, _, prompts, errors = projects_page
    await page.set_viewport_size({'width': 1440, 'height': 1000})
    await page.screenshot(path='/tmp/dream321-project-home-1440.png')
    await open_project(page)
    await page.get_by_label('Add source files', exact=True).set_input_files({'name': 'Brand guide.md', 'mimeType': 'text/markdown', 'buffer': b'Use plain language.\n<script>window.projectInjected=true</script>'})
    await expect(page.locator('.project-source-row')).to_contain_text('Brand guide.md')
    await expect(page.locator('.project-source-row')).to_contain_text('Text extracted')
    await page.get_by_role('button', name='Review reference', exact=True).click()
    await expect(page.get_by_label('Include in project context', exact=True)).not_to_be_checked()
    await page.get_by_label('Include in project context', exact=True).check()
    await page.get_by_role('button', name='Save document', exact=True).click()
    await expect(page.locator('[data-document-editor]')).to_contain_text('Document saved')
    await page.get_by_role('tab', name='Conversations', exact=True).click()
    await page.get_by_role('tab', name='Conversations', exact=True).focus()
    await page.keyboard.press('ArrowRight')
    await expect(page.get_by_role('tab', name='Documents', exact=True)).to_be_focused()
    await page.get_by_role('tab', name='Conversations', exact=True).click()
    for width in [1440, 390]:
        await page.set_viewport_size({'width': width, 'height': 1000})
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.locator('#dream-projects-page').evaluate('(el) => { el.scrollTop = 0; }')
        await page.screenshot(path=f'/tmp/dream321-project-detail-{width}.png')
        if width == 390:
            await page.locator('.project-context').scroll_into_view_if_needed()
            await page.screenshot(path='/tmp/dream321-project-sources-390.png')
    assert await page.evaluate('window.projectInjected === undefined')
    await page.get_by_role('button', name='New chat in project', exact=True).click()
    await expect(page.get_by_role('button', name='Return to project', exact=True)).to_be_visible()
    await page.get_by_role('button', name='Return to project', exact=True).click()
    await expect(page.locator('.project-detail-heading h2')).to_have_text('Website refresh')
    assert prompts == [] and errors == []


async def test_stale_rename_keeps_draft_and_late_search_cannot_replace_project(projects_page):
    _, page, library, alpha, _, prompts, errors = projects_page
    await open_project(page)
    row = await options(page, 'Homepage direction')
    await row.get_by_role('button', name='Rename', exact=True).click()
    await page.get_by_label('Conversation name', exact=True).fill('Keep my name')
    current = library.get(alpha['id'])
    library.update(alpha['id'], expected_revision=current['revision'], description='Changed elsewhere')
    await page.get_by_role('button', name='Save name', exact=True).click()
    await expect(page.locator('#dream-projects-page .library-status')).to_contain_text('changed')
    await expect(page.get_by_label('Conversation name', exact=True)).to_have_value('Keep my name')
    await page.get_by_role('button', name='Cancel rename', exact=True).click()
    ready, release = asyncio.Event(), asyncio.Event()
    async def delayed(route):
        ready.set(); await release.wait()
        await route.fulfill(json={'sessions': [{'id': 'foreign', 'title': 'Old search result'}]})
    await page.route('**/sessions/search?**', delayed)
    await page.get_by_label('Search conversations', exact=True).fill('old')
    await asyncio.wait_for(ready.wait(), 2)
    await open_project(page, 'Garden notes')
    async with page.expect_response('**/sessions/search?**'):
        release.set()
    await expect(page.locator('.project-detail')).not_to_contain_text('Old search result')
    assert prompts == [] and errors == []


@pytest.mark.parametrize('failure', ['dropped', 'committed_400'])
async def test_unknown_managed_creation_retains_draft_without_duplicate_replay(chat, failure):
    from dream.projects.library import ProjectLibrary
    _, page, prompts, _ = chat
    writes = []
    async def lost_response(route):
        if route.request.method != 'POST':
            return await route.continue_()
        writes.append(route.request.post_data_json)
        library = ProjectLibrary()
        library.create(**writes[-1])
        if failure == 'committed_400':
            return await route.fulfill(status=400, json={'error': 'Post-save storage check failed'})
        await route.abort()
    await page.route('**/api/projects', lost_response)
    await page.locator('#dream-nav-projects').click()
    await page.get_by_role('button', name='New project', exact=True).click()
    await page.get_by_label('Project name', exact=True).fill('Keep this project')
    await page.get_by_role('button', name='Save project', exact=True).click()
    await expect(page.get_by_role('button', name='Save project', exact=True)).to_be_disabled()
    await expect(page.get_by_label('Project name', exact=True)).to_have_value('Keep this project')
    await expect(page.locator('#dream-projects-page .library-detail')).to_contain_text('Save outcome unknown')
    await page.get_by_role('button', name='Refresh saved projects', exact=True).click()
    await expect(page.locator('#dream-projects-page .library-list')).to_contain_text('Keep this project')
    await expect(page.get_by_role('button', name='Save project', exact=True)).to_be_disabled()
    assert len(writes) == len(ProjectLibrary().list()) == 1
    assert prompts == []


@pytest.mark.parametrize('failure', ['dropped', 'committed_400'])
async def test_unknown_source_upload_requires_refresh_and_move_conflict_keeps_target(projects_page, failure):
    _, page, library, alpha, beta, prompts, errors = projects_page
    await open_project(page)
    imports = []
    async def lost_import(route):
        if route.request.method == 'POST':
            imports.append(route.request.url)
            if failure == 'committed_400':
                response = await route.fetch()
                assert response.ok
                return await route.fulfill(status=400, json={'error': 'Post-save storage check failed'})
            return await route.abort()
        return await route.continue_()
    await page.route('**/sources?**', lost_import)
    await page.get_by_label('Add source files', exact=True).set_input_files({'name': 'notes.txt', 'mimeType': 'text/plain', 'buffer': b'Notes'})
    await expect(page.get_by_label('Add source files', exact=True)).to_be_disabled()
    await expect(page.locator('.project-source-drop')).to_contain_text('outcome is unknown')
    await page.get_by_role('button', name='Refresh sources', exact=True).click()
    await expect(page.get_by_label('Add source files', exact=True)).to_be_enabled()
    assert len(imports) == 1
    if failure == 'committed_400':
        await expect(page.locator('.project-source-row')).to_contain_text('notes.txt')
    row = await options(page, 'Homepage direction')
    await row.get_by_role('button', name='Move to project', exact=True).click()
    await page.get_by_label('Destination project', exact=True).select_option(beta['id'])
    current = library.get(beta['id'])
    library.update(beta['id'], expected_revision=current['revision'], description='Changed destination')
    await page.get_by_role('button', name='Move conversation', exact=True).click()
    await expect(page.locator('#dream-projects-page .library-status')).to_contain_text('changed')
    await expect(page.get_by_label('Destination project', exact=True)).to_have_value(beta['id'])
    assert 'homepage' in [s['id'] for s in library.sessions(alpha['id'])]
    assert prompts == [] and errors == []


async def test_delayed_catalog_cannot_hide_newly_created_project(projects_page):
    _, page, library, _, _, prompts, errors = projects_page
    old_rows = library.list()
    ready, release = asyncio.Event(), asyncio.Event()
    delayed = False
    async def catalog(route):
        nonlocal delayed
        if route.request.method == 'GET' and not delayed:
            delayed = True
            ready.set(); await release.wait()
            return await route.fulfill(json={'projects': old_rows})
        return await route.continue_()
    await page.route('**/api/projects', catalog)
    await page.locator('#dream-projects-page .library-heading').get_by_role('button', name='Refresh', exact=True).click()
    await asyncio.wait_for(ready.wait(), 2)
    await page.get_by_role('button', name='New project', exact=True).click()
    await page.get_by_label('Project name', exact=True).fill('Newest project')
    await page.get_by_role('button', name='Save project', exact=True).click()
    await expect(page.locator('.project-detail-heading h2')).to_have_text('Newest project')
    async with page.expect_response('**/api/projects'):
        release.set()
    await expect(page.locator('#dream-projects-page .library-list')).to_contain_text('Newest project')
    await expect(page.locator('.project-detail-heading h2')).to_have_text('Newest project')
    assert len(library.list()) == 3
    assert prompts == [] and errors == []
