"""Factory launch hierarchy and recovery through shipped assets and fake APIs."""
import asyncio

import pytest
from playwright.async_api import expect

from test_deepsleep_ui import board_page
from test_factory_folder_picker_ui import bridge, reply
from test_factory_workspace_ui import repository_dialog


@pytest.mark.parametrize('width', [1500, 700, 390])
async def test_three_groups_and_keyboard_disclosures_fit_viewport(board_page, width):
    page, api, errors = board_page
    await page.set_viewport_size({'width': width, 'height': 844})
    dialog = await repository_dialog(page)
    await expect(dialog.locator(':scope > .ds-terminal-group')).to_have_count(3)
    await expect(dialog.get_by_label('Session repository folder', exact=True)).to_be_focused()
    await expect(dialog.locator('.ds-terminal-connection')).to_have_text('Claude · Native CLI')
    await expect(dialog.get_by_label('New terminal provider')).to_be_hidden()
    await expect(dialog.get_by_label('Saved repository', exact=True)).to_be_hidden()
    await expect(dialog.get_by_role('combobox', name='New terminal model', exact=True)).to_be_visible()
    await expect(dialog.get_by_role('combobox', name='New terminal effort', exact=True)).to_be_visible()
    await expect(dialog.get_by_label('Nickname (optional)')).to_be_visible()
    assert await dialog.evaluate('n => n.scrollWidth <= n.clientWidth + 1')
    await page.screenshot(path=f'/tmp/dream428-terminal-{width}.png')

    advanced = dialog.locator('.ds-terminal-advanced > summary')
    await advanced.focus()
    await advanced.press('Enter')
    await expect(dialog.get_by_label('New terminal provider')).to_be_visible()
    await page.keyboard.press('Tab')
    await expect(dialog.get_by_label('New terminal provider')).to_be_focused()
    await dialog.get_by_label('New terminal provider').select_option('codex')
    await dialog.get_by_label('Terminal experience').select_option('dream')
    await expect(dialog.locator('.ds-terminal-connection')).to_have_text('Codex · Dream workflow')
    await advanced.press('Enter')
    await expect(dialog.get_by_label('New terminal provider')).to_be_hidden()
    await expect(dialog.locator('.ds-terminal-connection')).to_be_visible()
    await dialog.get_by_label('Nickname (optional)').fill('Keyboard draft')
    await page.keyboard.press('Escape')
    await expect(dialog).not_to_be_visible()
    await expect(page.get_by_role('button', name='Add terminal', exact=True)).to_be_focused()
    dialog = await repository_dialog(page)
    await expect(dialog.get_by_label('Nickname (optional)')).to_have_value('Keyboard draft')
    assert not api.calls and not errors


async def effort_catalog(page):
    from urllib.parse import parse_qs, urlparse

    async def catalog(route):
        query = parse_qs(urlparse(route.request.url).query)
        values = route.request.post_data_json if route.request.method == 'POST' else {k: v[0] for k, v in query.items()}
        await route.fulfill(json={'provider': values['provider'], 'transport': values['transport'],
                                 'state': 'ready', 'models': [
            {'id': 'effort-fixture', 'efforts': ['low', 'high'], 'catalog_source': 'fixture_provider'},
            {'id': 'no-effort-fixture', 'efforts': [], 'catalog_source': 'fixture_provider'},
        ]})

    await page.route('**/api/model-catalog**', catalog)


async def test_native_effort_payload_and_failure_preservation(board_page):
    page, api, errors = board_page
    await effort_catalog(page)
    dialog = await repository_dialog(page)
    await dialog.get_by_role('button', name='Refresh new terminal model catalog').click()
    model = dialog.get_by_role('combobox', name='New terminal model', exact=True)
    await expect(model.locator('option[value="effort-fixture"]')).to_have_count(1)
    await model.select_option('effort-fixture')
    effort = dialog.get_by_role('combobox', name='New terminal effort', exact=True)
    assert await effort.locator('option').evaluate_all('ns => ns.map(n => n.value)') == ['', 'low', 'high']
    await effort.select_option('high')
    api.fail = 'create'
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog.locator('.ds-dialog-status')).to_contain_text('Terminal is busy')
    await expect(effort).to_have_value('high')
    await expect(effort).to_be_enabled()
    assert api.calls[-1]['initial_effort'] == 'high'
    await dialog.get_by_role('button', name='Cancel add terminal').click()
    dialog = await repository_dialog(page)
    await expect(effort).to_have_value('high')
    api.fail = None
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog).not_to_be_visible()
    assert len(api.calls) == 2 and len(api.state['nodes']) == 1
    assert api.calls[-1]['initial_effort'] == 'high'
    assert not errors


async def test_model_change_clears_effort_and_workflow_omits_override(board_page):
    page, api, errors = board_page
    await effort_catalog(page)
    dialog = await repository_dialog(page)
    await dialog.get_by_role('button', name='Refresh new terminal model catalog').click()
    model = dialog.get_by_role('combobox', name='New terminal model', exact=True)
    await expect(model.locator('option[value="effort-fixture"]')).to_have_count(1)
    effort = dialog.get_by_role('combobox', name='New terminal effort', exact=True)
    await model.select_option('effort-fixture')
    await effort.select_option('high')
    await model.select_option('no-effort-fixture')
    await expect(effort).to_have_value('')
    assert await effort.locator('option').evaluate_all('ns => ns.map(n => n.value)') == ['']
    await model.select_option('effort-fixture')
    await effort.select_option('high')
    await dialog.locator('.ds-terminal-advanced > summary').click()
    await dialog.get_by_label('Terminal experience').select_option('dream')
    await expect(dialog.get_by_label('New terminal effort')).to_be_hidden()
    await expect(dialog.get_by_label('New terminal effort')).to_be_disabled()
    await expect(dialog.get_by_role('button', name='Refresh new terminal model catalog')).to_be_enabled()
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog).not_to_be_visible()
    assert len(api.calls) == 1 and api.calls[0]['profile'] == 'dream'
    assert 'initial_effort' not in api.calls[0]
    assert not errors


async def test_saved_folders_and_picker_cancel_preserve_exact_draft(board_page):
    page, api, errors = board_page
    await page.route('**/api/projects', lambda r: r.fulfill(json={'projects': [
        {'name': 'Research', 'workspace': '/work/research '},
    ]}))
    await bridge(page)
    dialog = await repository_dialog(page)
    saved = dialog.get_by_label('Saved repository', exact=True)
    await expect(saved.locator('option[value="/work/research "]')).to_have_count(1)
    disclosure = dialog.locator('.ds-repo-picker > details > summary')
    await disclosure.focus()
    await disclosure.press('Enter')
    await saved.select_option('/work/research ')
    folder = dialog.get_by_label('Session repository folder', exact=True)
    await expect(folder).to_have_value('/work/research ')
    await expect(folder).to_be_focused()
    await dialog.get_by_role('button', name='Browse for repository folder').click()
    await reply(page, None)
    await expect(folder).to_have_value('/work/research ')
    await expect(dialog.locator('.ds-repo-picker-status')).to_have_text('Folder selection cancelled.')
    await dialog.get_by_role('button', name='Browse for repository folder').click()
    stale = await page.evaluate('folderRequests.at(-1).request_id')
    await dialog.get_by_role('button', name='Cancel add terminal').click()
    dialog = await repository_dialog(page)
    await reply(page, '/work/stale', stale)
    await expect(folder).to_have_value('/work/research ')
    assert not api.calls and not errors


async def test_catalog_refresh_error_preserves_chosen_model_and_launch_draft(board_page):
    page, api, errors = board_page
    dialog = await repository_dialog(page)
    model = dialog.get_by_role('combobox', name='New terminal model', exact=True)
    await expect(model.locator('option[value="opus-fixture"]')).to_have_count(1)
    await model.select_option('opus-fixture')
    await expect(dialog.locator('.model-catalog-status')).to_contain_text('Source: fixture provider')
    outage = {'on': True}

    async def unavailable(route):
        if outage['on']:
            await route.fulfill(status=503, json={'error': 'Fixture catalog unavailable'})
        else:
            await route.fallback()
    await page.route('**/api/model-catalog**', unavailable)
    refresh = dialog.get_by_role('button', name='Refresh new terminal model catalog')
    await refresh.click()
    await expect(dialog.locator('.model-catalog-status')).to_contain_text('Fixture catalog unavailable')
    await expect(model).to_have_value('opus-fixture')
    await expect(model.locator('option:checked')).to_have_js_property('disabled', True)
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    assert not api.calls
    # DREAM-439: an unavailable list never turns into a typed model ID.
    await expect(model.locator('option[value="__custom__"]')).to_have_count(0)
    await expect(dialog.get_by_label('Custom new terminal model ID', exact=True)).to_be_hidden()
    outage['on'] = False
    await refresh.click()
    await expect(refresh).to_be_enabled()
    await expect(model.locator('option[value="opus-fixture"]')).to_have_js_property('disabled', False)
    await expect(model).to_have_value('opus-fixture')
    await dialog.get_by_label('Session repository folder', exact=True).fill('/work/draft ')
    await dialog.get_by_label('Nickname (optional)').fill('Keep draft')
    api.fail = 'create'
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog.locator('.ds-dialog-status')).to_contain_text('Terminal is busy')
    await expect(model).to_have_value('opus-fixture')
    await expect(dialog.get_by_label('Nickname (optional)')).to_have_value('Keep draft')
    api.fail = None
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog).not_to_be_visible()
    assert len(api.calls) == 2 and len(api.state['nodes']) == 1
    assert api.calls[-1] == {'action': 'create', 'provider': 'anthropic', 'model': 'opus-fixture',
                            'profile': 'native', 'workspace': '/work/draft ', 'title': 'Keep draft'}
    assert not errors


async def test_loading_and_saved_folder_failure_do_not_block_manual_path(board_page):
    page, api, errors = board_page
    release = asyncio.Event()

    async def projects(route):
        await release.wait()
        await route.fulfill(status=503, json={'error': 'Unavailable'})

    await page.route('**/api/projects', projects)
    dialog = await repository_dialog(page)
    await expect(dialog.locator('.ds-repo-picker-status')).to_have_text('Loading saved repositories…')
    await dialog.get_by_label('Session repository folder', exact=True).fill('/work/manual ')
    release.set()
    await expect(dialog.locator('.ds-repo-picker-status')).to_contain_text('You can still enter an existing folder')
    await expect(dialog.get_by_role('button', name='Create terminal', exact=True)).to_be_enabled()
    await expect(dialog.get_by_label('Session repository folder', exact=True)).to_have_value('/work/manual ')
    await expect(dialog.locator('.ds-saved-folders-empty')).to_be_hidden()
    assert not api.calls and not errors


@pytest.mark.parametrize('board_page', [{'workspace': '/work/current'}, {'workspace': ''}], indirect=True)
async def test_saved_folders_empty_message_requires_no_current_folder(board_page):
    page, api, errors = board_page
    current = api.state['workspace']
    dialog = await repository_dialog(page)
    await expect(dialog.locator('.ds-repo-picker-status')).to_be_empty()
    await dialog.locator('.ds-repo-picker > details > summary').click()
    empty = dialog.locator('.ds-saved-folders-empty')
    if current:
        await expect(empty).to_be_hidden()
        await expect(dialog.get_by_label('Saved repository', exact=True)).to_contain_text('Current Chat repository')
    else:
        await expect(empty).to_be_visible()
        await expect(empty).to_contain_text('Browse to a folder or enter its path')
    assert not api.calls and not errors
