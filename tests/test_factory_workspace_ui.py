"""Repository-bound Factory sessions through the shipped UI; no provider calls."""
import asyncio
from pathlib import Path

import pytest
from playwright.async_api import expect

import test_deepsleep_ui as board_fixture
from test_deepsleep_ui import sync

board_page = board_fixture.board_page


async def repository_dialog(page):
    await page.get_by_role('button', name='Add terminal', exact=True).click()
    dialog = page.get_by_role('dialog', name='New terminal', exact=True)
    await expect(dialog).to_be_visible()
    return dialog


async def create_session(page, workspace, name, provider='anthropic'):
    dialog = await repository_dialog(page)
    await dialog.get_by_label('Session repository folder', exact=True).fill(workspace)
    if not await dialog.locator('.ds-terminal-advanced').evaluate('node => node.open'):
        await dialog.locator('.ds-terminal-advanced > summary').click()
    await dialog.get_by_label('New terminal provider').select_option(provider)
    await dialog.get_by_label('Terminal experience').select_option('dream')
    await dialog.get_by_role('combobox', name='New terminal model', exact=True).select_option(
        {'anthropic': 'opus-fixture', 'codex': 'codex-fixture'}[provider])
    await dialog.get_by_label('Nickname (optional)').fill(name)
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog).not_to_be_visible()


@pytest.mark.parametrize('width,height', [(1500, 980), (390, 844)])
async def test_three_concurrent_repositories_keep_paths_and_terminal_identity(board_page, width, height):
    page, api, errors = board_page
    await page.set_viewport_size({'width': width, 'height': height})
    repos = ['/work/alpha', '/work/beta', '/work/TV project ']
    await page.route('**/api/projects', lambda route: route.fulfill(json={
        'projects': [{'name': 'Alpha', 'workspace': repos[0]}, {'name': 'Beta', 'workspace': repos[1]}],
    }))
    dialog = await repository_dialog(page)
    await expect(dialog.get_by_label('Saved repository', exact=True)).to_contain_text('Alpha')
    await dialog.locator('.ds-repo-picker > details > summary').click()
    await dialog.get_by_label('Saved repository', exact=True).select_option(repos[0])
    await expect(dialog.get_by_label('Session repository folder', exact=True)).to_have_value(repos[0])
    await dialog.get_by_label('Nickname (optional)').fill('Research')
    await dialog.locator('.ds-terminal-advanced > summary').click()
    await dialog.get_by_label('Terminal experience').select_option('dream')
    await dialog.get_by_role('combobox', name='New terminal model', exact=True).select_option('opus-fixture')
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog).not_to_be_visible()
    await create_session(page, repos[1], 'Build', 'codex')
    await create_session(page, repos[2], 'Review')
    assert [c['workspace'] for c in api.calls if c['action'] == 'create'] == repos
    assert [n['workspace'] for n in api.state['nodes']] == repos
    await expect(page.locator('.ds-node')).to_have_count(3)
    for card, repo in zip(await page.locator('.ds-node').all(), repos, strict=True):
        await expect(card.locator('.ds-title-repo')).to_have_attribute('title', 'Session repository: ' + repo)
        await expect(card.get_by_label('Session repository', exact=True)).to_have_attribute(
            'title', 'Session repository: ' + repo + '\nFixed at launch; this is not the terminal’s live working directory.')
    await page.evaluate('window.originalTerminals = [...fixtureTerminals]')
    first = page.locator('.ds-node').first
    await first.get_by_role('button', name='Maximize Research', exact=True).click()
    await first.locator('.xterm-helper-textarea').focus()
    await page.keyboard.type('cd /work/elsewhere')
    await page.keyboard.press('Enter')
    assert any(n == 'node-1' and m.get('type') == 'input' for n, m in api.socket_messages)
    await first.get_by_role('button', name='Session details for Research', exact=True).click()
    details = page.get_by_role('dialog', name='Session details for Research', exact=True)
    await expect(details.get_by_label('Session repository path')).to_have_text(repos[0])
    repo_note = details.locator(':scope > .ds-session-note')
    await expect(repo_note).to_have_text('Repository fixed at launch.')
    await expect(repo_note).to_have_attribute(
        'title', 'Directory changes do not retarget this session or other sessions.')
    await details.get_by_role('button', name='Close session details').press('Enter')
    await sync(page)
    assert [n['workspace'] for n in api.state['nodes']] == repos
    assert await page.evaluate('fixtureTerminals.length === 3 && fixtureTerminals.every((t,i) => t === originalTerminals[i])')
    assert len(api.sockets) == 3
    evidence = Path('/tmp/dream406-ui')
    evidence.mkdir(exist_ok=True)
    await page.screenshot(path=str(evidence / f'factory-repositories-{width}.png'), full_page=True)
    assert not errors


async def test_new_session_defaults_follow_chat_without_rebinding_existing_sessions(board_page):
    page, api, errors = board_page
    await create_session(page, '/work/first', 'First')
    await expect(page.locator('.ds-node .xterm-helper-textarea')).to_be_focused()
    api.state['default_workspace'] = '/work/second '
    dialog = await repository_dialog(page)
    await expect(dialog.get_by_label('Session repository folder', exact=True)).to_have_value('/work/second ')
    await dialog.get_by_label('Session repository folder', exact=True).press('Escape')
    await expect(dialog).not_to_be_visible()
    await expect(page.get_by_role('button', name='Add terminal', exact=True)).to_be_focused()
    assert api.state['nodes'][0]['workspace'] == '/work/first'
    assert len(api.sockets) == 1
    assert not errors


async def test_invalid_repo_and_refused_launch_keep_draft_and_retry_once(board_page):
    page, api, errors = board_page
    dialog = await repository_dialog(page)
    folder = dialog.get_by_label('Session repository folder', exact=True)
    await folder.fill('   ')
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog.locator('.ds-dialog-status')).to_contain_text('Choose a repository folder')
    assert not [c for c in api.calls if c['action'] == 'create']
    await folder.fill('/work/folder with space ')
    await dialog.get_by_label('Nickname (optional)').fill('Keep my draft')
    await dialog.get_by_role('combobox', name='New terminal model', exact=True).select_option('opus-fixture')
    api.fail = 'create'
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog.locator('.ds-dialog-status')).to_contain_text('Terminal is busy')
    await expect(folder).to_have_value('/work/folder with space ')
    await expect(dialog.get_by_label('Nickname (optional)')).to_have_value('Keep my draft')
    await expect(dialog.get_by_role('combobox', name='New terminal model', exact=True)).to_have_value('opus-fixture')
    await dialog.get_by_role('button', name='Cancel add terminal').click()
    dialog = await repository_dialog(page)
    await expect(folder).to_have_value('/work/folder with space ')
    api.fail = None
    await dialog.get_by_role('button', name='Create terminal', exact=True).press('Enter')
    await expect(dialog).not_to_be_visible()
    assert len([c for c in api.calls if c['action'] == 'create']) == 2
    assert len(api.state['nodes']) == 1
    assert not errors


async def test_saved_repo_failure_and_pending_launch_never_duplicate_creation(board_page):
    page, api, errors = board_page
    await page.route('**/api/projects', lambda route: route.fulfill(status=503, json={'error': 'Unavailable'}))
    release = asyncio.Event()
    requests = []

    async def delayed(route):
        body = route.request.post_data_json if route.request.method == 'POST' else None
        if body and body.get('action') == 'create':
            requests.append(body)
            await release.wait()
        await api.route(route)

    await page.route('**/api/deepsleep', delayed)
    dialog = await repository_dialog(page)
    await expect(dialog.locator('.ds-repo-picker-status')).to_contain_text('You can still enter an existing folder')
    await dialog.get_by_label('Session repository folder', exact=True).fill('/work/manual ')
    create = dialog.get_by_role('button', name='Create terminal', exact=True)
    await create.click()
    await expect(create).to_be_disabled()
    await create.evaluate('(button) => { button.click(); button.click(); }')
    release.set()
    await expect(dialog).not_to_be_visible()
    assert len(requests) == 1 and requests[0]['workspace'] == '/work/manual '
    assert len(api.state['nodes']) == 1
    assert not errors


async def test_cross_repository_connection_is_explained_without_dispatch(board_page):
    page, api, errors = board_page
    await create_session(page, '/work/first', 'First')
    await create_session(page, '/work/second', 'Second')
    await page.get_by_role('button', name='Link from First', exact=True).click()
    await page.get_by_role('button', name='Link to Second', exact=True).click()
    await expect(page.locator('.ds-feedback')).to_contain_text('Automatic links must stay within one repository')
    assert not [c for c in api.calls if c['action'] in {'link', 'factory_flow_link'}]
    assert not api.state['links']
    assert not errors


async def test_unknown_launch_outcome_blocks_replay_and_keeps_repo_draft(board_page):
    page, api, errors = board_page
    requests = []

    async def unavailable(route):
        body = route.request.post_data_json if route.request.method == 'POST' else None
        if body and body.get('action') == 'create':
            requests.append(body)
            await route.abort('failed')
        else:
            await api.route(route)

    await page.route('**/api/deepsleep', unavailable)
    dialog = await repository_dialog(page)
    await dialog.get_by_label('Session repository folder', exact=True).fill('/work/uncertain ')
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog.get_by_role('button', name='Create terminal', exact=True)).to_be_disabled()
    await expect(dialog.locator('.ds-dialog-status')).to_contain_text('check whether the terminal opened before trying again')
    await expect(dialog.get_by_label('Session repository folder', exact=True)).to_have_value('/work/uncertain ')
    await dialog.get_by_role('button', name='Create terminal', exact=True).evaluate('(b) => b.click()')
    assert len(requests) == 1
    await dialog.get_by_role('button', name='Cancel add terminal').click()
    await expect(page.get_by_role('button', name='Add terminal', exact=True)).to_be_disabled()
    assert not errors


@pytest.mark.parametrize('width,height', [(1500, 980), (390, 844)])
async def test_file_panel_is_tall_resizable_scoped_and_stays_open(board_page, width, height):
    page, api, errors = board_page
    await page.set_viewport_size({'width': width, 'height': height})
    file_calls = []

    async def files(route):
        body = route.request.post_data_json
        file_calls.append(body)
        workspace = next(n['workspace'] for n in api.state['nodes'] if n['id'] == body['node'])
        await route.fulfill(json={'workspace': workspace, 'path': body['path'], 'entries': [
            {'name': f'file-{i}.md', 'path': f'file-{i}.md', 'directory': False} for i in range(30)
        ]})

    await page.route('**/api/deepsleep/files', files)
    await create_session(page, '/work/alpha ', 'Alpha')
    await create_session(page, '/work/beta', 'Beta', 'codex')
    card = page.locator('[data-node="node-1"]')
    await card.get_by_role('button', name='File explorer for Alpha').click()
    explorer = card.get_by_role('region', name='Files in Alpha')
    second = page.locator('[data-node="node-2"]')
    await expect(second.locator('.ds-file-explorer')).to_be_hidden()
    await expect(explorer.get_by_role('button', name='Add file file-0.md', exact=True)).to_be_visible()
    assert file_calls == [{'node': 'node-1', 'path': ''}]
    initial = await explorer.bounding_box()
    content = await card.locator('.ds-content').bounding_box()
    assert initial['height'] > 250 and abs(initial['height'] - content['height']) < 3
    resize = explorer.get_by_role('separator', name='Resize file explorer')
    await resize.focus()
    await resize.press('ArrowRight')
    assert (await explorer.bounding_box())['width'] > initial['width']
    await explorer.get_by_role('button', name='Expand or restore terminal for files').press('Enter')
    await expect(card).to_have_class(__import__('re').compile('ds-maximized'))
    await expect(explorer).to_be_visible()
    card_box = await card.bounding_box()
    files_button = await card.get_by_role('button', name='File explorer for Alpha').bounding_box()
    assert files_button['x'] >= card_box['x']
    assert files_button['x'] + files_button['width'] <= card_box['x'] + card_box['width']
    expanded = await explorer.bounding_box()
    if width > 700:
        assert expanded['height'] > initial['height']
    else:
        # Maximizing also narrows the oversized canvas tile to the phone's
        # visible width; the footer may wrap and use another row.
        viewport = await page.locator('.ds-viewport').bounding_box()
        content = await card.locator('.ds-content').bounding_box()
        assert card_box['width'] >= viewport['width'] - 14
        assert card_box['height'] >= viewport['height'] - 14
        assert card_box['y'] >= viewport['y']
        assert card_box['y'] + card_box['height'] <= viewport['y'] + viewport['height'] + 1
        assert abs(expanded['height'] - content['height']) < 3
    # Pointer resize in both the wide dock and the narrow overlay.
    bounds = await resize.bounding_box()
    await page.mouse.move(bounds['x'] + bounds['width'] / 2, bounds['y'] + 80)
    await page.mouse.down()
    await page.mouse.move(bounds['x'] + bounds['width'] / 2 - 40, bounds['y'] + 80)
    await page.mouse.up()
    assert (await explorer.bounding_box())['width'] < expanded['width'] - 25
    if width > 700:
        terminal = await card.locator('.ds-terminal').bounding_box()
        files_box = await explorer.bounding_box()
        assert terminal['x'] >= files_box['x'] + files_box['width'] - 2
        assert terminal['width'] > 260
    else:
        files_box = await explorer.bounding_box()
        assert files_box['x'] >= 0 and files_box['x'] + files_box['width'] <= width
    await explorer.get_by_role('button', name='Add file file-0.md', exact=True).click()
    await expect(explorer).to_be_visible()
    typed = ''.join(m.get('data', '') for n, m in api.socket_messages if n == 'node-1' and m.get('type') == 'input')
    assert '/work/alpha /file-0.md' in typed and '\r' not in typed and '\n' not in typed
    assert not [m for n, m in api.socket_messages if n == 'node-2' and m.get('type') == 'input']
    evidence = Path('/tmp/dream406-ui')
    evidence.mkdir(exist_ok=True)
    await page.screenshot(path=str(evidence / f'factory-files-{width}.png'), full_page=True)
    await explorer.get_by_role('button', name='Add file file-0.md', exact=True).press('Escape')
    await expect(explorer).to_be_hidden()
    await expect(card.get_by_role('button', name='File explorer for Alpha')).to_be_focused()
    await card.get_by_role('button', name='File explorer for Alpha').click()
    await expect(explorer).to_be_visible()
    assert len(file_calls) == 1  # Reopening keeps the directory and listing.
    await explorer.get_by_role('button', name='Expand or restore terminal for files').click()
    await second.get_by_role('button', name='File explorer for Beta').click()
    beta_files = second.get_by_role('region', name='Files in Beta')
    await expect(beta_files.locator('.ds-file-repo')).to_have_text('/work/beta')
    await beta_files.get_by_role('button', name='Add file file-1.md', exact=True).click()
    assert file_calls == [{'node': 'node-1', 'path': ''}, {'node': 'node-2', 'path': ''}]
    beta_input = ''.join(m.get('data', '') for n, m in api.socket_messages if n == 'node-2' and m.get('type') == 'input')
    assert '/work/beta/file-1.md' in beta_input and '/work/alpha' not in beta_input
    assert ''.join(m.get('data', '') for n, m in api.socket_messages if n == 'node-1' and m.get('type') == 'input') == typed
    await expect(explorer).to_be_visible()  # The other terminal's panel is independent.
    assert len(api.sockets) == 2
    assert not [c for c in api.calls if c['action'] == 'restart']
    assert not errors
