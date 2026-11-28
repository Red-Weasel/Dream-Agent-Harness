"""Factory action bridge through the shipped shell; isolated server, no providers."""
import pytest
from playwright.async_api import expect

from test_deepsleep_ui import BoardAPI
from test_frontier_switches_ui import frontiers


async def factory_shell(frontiers, native=False):
    page, _, _, errors = frontiers
    api = BoardAPI()
    await page.route('**/api/deepsleep', api.route)
    await page.route('**/api/model-catalog**', api.catalog)
    await page.route_web_socket('**/ws/deepsleep/*', api.socket)
    await page.locator('#dream-nav-deepsleep').click()
    if native:
        await page.evaluate("document.documentElement.classList.add('dream-native')")
    await expect(page.locator('#dream-deepsleep')).to_be_visible()
    await expect(page.get_by_label('New terminal provider')).to_have_value('anthropic')
    identity = await page.evaluate('({session_id: DREAM_SESSION.session_id, workspace: DREAM_SESSION.workspace})')
    return page, api, errors, identity


async def dispatch(page, identity, control, **updates):
    return await page.evaluate('message => DreamDeepSleepToolbar.dispatch(message)',
                               {**identity, 'control': control, **updates})


@pytest.mark.parametrize('native', [False, True])
async def test_toolbar_actions_open_reachable_dialogs_without_starting_work(frontiers, native):
    page, api, errors, identity = await factory_shell(frontiers, native)
    state = await page.evaluate('DreamDeepSleepToolbar.state()')
    assert set(state['controls']) == {'add', 'node', 'templates', 'tile', 'group',
                                      'connections', 'preview', 'refresh', 'settings', 'menu'}
    assert await dispatch(page, identity, 'add')
    dialog = page.get_by_role('dialog', name='New terminal', exact=True)
    await expect(dialog).to_be_visible()
    await expect(dialog.get_by_label('Session repository folder', exact=True)).to_be_focused()
    await expect(dialog.get_by_label('Terminal experience')).to_be_hidden()
    await expect(dialog.get_by_role('combobox', name='New terminal model', exact=True)).to_be_visible()
    await expect(dialog.get_by_role('button', name='Create terminal', exact=True)).to_be_visible()
    await dialog.locator('.ds-terminal-advanced > summary').click()
    await expect(dialog.get_by_label('New terminal provider')).to_be_visible()
    await expect(dialog.get_by_label('Terminal experience')).to_be_visible()
    assert api.calls == []
    await expect(page.get_by_label('Run workflow',exact=True)).to_be_visible()
    await expect(page.get_by_label('Show workflow runs',exact=True)).to_be_visible()
    await dialog.get_by_role('button', name='Cancel add terminal').click()
    assert await dispatch(page, identity, 'menu')
    menu = page.get_by_role('dialog', name='Workspace menu', exact=True)
    await expect(menu).to_be_visible()
    await expect(menu.get_by_role('button', name='Sync workspace')).to_be_visible()
    await menu.get_by_role('button', name='Workspace settings', exact=True).click()
    settings = page.get_by_role('dialog', name='Workspace settings', exact=True)
    await expect(settings.get_by_label('Your message label')).to_be_visible()
    await settings.get_by_role('button', name='Close workspace settings').click()
    assert await dispatch(page, identity, 'node')
    await page.get_by_role('dialog',name='Add operation').get_by_role('button',name='Agent task',exact=True).click()
    node = page.get_by_role('dialog', name='New operation')
    await expect(node).to_be_visible()
    await expect(node.get_by_label('Step title')).to_be_focused()
    await expect(node.get_by_label('Step instructions')).to_be_visible()
    await node.get_by_role('button', name='Cancel new instruction node').click()
    # Opening/cancelling setup must not create a terminal or run an agent.
    assert not any(call['action'] in ('create', 'factory_create', 'factory_run', 'group', 'send')
                   for call in api.calls)
    assert not errors


async def test_bridge_refuses_stale_identity_removed_controls_and_inactive_workspace(frontiers):
    page, api, errors, identity = await factory_shell(frontiers)
    for control in ('add', 'node', 'menu'):
        for changes in ({'session_id': 'stale'}, {'workspace': '/different-workspace'},
                        {'value': 'unexpected'}, {'extra': 'unexpected'}):
            assert not await dispatch(page, identity, control, **changes)
    for control in ('characters', 'layout', 'provider', 'name', 'shell', '__proto__'):
        assert not await dispatch(page, identity, control)
    assert not await page.get_by_role('dialog').count()
    # Closed dialogs exist in the DOM but none should be open after rejected calls.
    assert await page.locator('dialog[open]').count() == 0
    add = page.get_by_role('button', name='Add terminal', exact=True)
    await add.evaluate('button => button.disabled = true')
    assert not await dispatch(page, identity, 'add')
    await add.evaluate('button => button.disabled = false')
    await page.locator('#dream-nav-chat').click()
    for control in ('add', 'node', 'menu'):
        assert not await dispatch(page, identity, control)
    assert api.calls == []
    assert not errors
