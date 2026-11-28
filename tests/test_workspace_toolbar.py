"""Header bridge drives the actual shipped DeepSleep controls, not a second API."""
from pathlib import Path

import pytest
from playwright.async_api import expect
from test_deepsleep_ui import board_page
from test_deepsleep_ui import BoardAPI
from test_frontier_switches_ui import frontiers

STATIC = Path(__file__).resolve().parents[1] / 'dream/gui/static'


async def test_complete_shell_header_mobile_navigation_offset_and_pointer_controls(frontiers):
    page, _, _, errors = frontiers
    api = BoardAPI()
    await page.route('**/api/deepsleep', api.route)
    await page.route_web_socket('**/ws/deepsleep/*', api.socket)
    await page.set_viewport_size({'width': 1680, 'height': 1040})
    await page.locator('#dream-nav-deepsleep').click()
    header = page.locator('#dream-deepsleep-header')
    await expect(header).to_be_visible()
    for width in (390, 1680, 390):
        await page.set_viewport_size({'width': width, 'height': 844})
        await page.wait_for_function('''() => {
            const header = document.querySelector('body > header').getBoundingClientRect();
            const board = document.querySelector('#dream-deepsleep').getBoundingClientRect();
            return header.height > 0 && Math.abs(board.top - header.bottom) < 1;
        }''')
        if width == 390:
            nav = await page.locator('#dream-nav').bounding_box()
            top = await page.locator('body > header').bounding_box()
            assert top['y'] >= nav['y'] + nav['height'] - 1
        # a header control that shows it was pressed: Message board (the Characters switch this used is retired)
        toggle = header.get_by_role('button', name='Message Board: show connections and delivery activity', exact=True)
        await toggle.scroll_into_view_if_needed()
        box = await toggle.bounding_box()
        before = await toggle.get_attribute('aria-expanded')
        await page.mouse.click(box['x'] + box['width']/2, box['y'] + box['height']/2)
        await expect(toggle).to_have_attribute('aria-expanded', 'false' if before == 'true' else 'true')
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    await page.locator('#dream-nav-chat').click()
    await expect(header).to_be_hidden()
    assert not errors


async def install_bridge(page):
    await page.evaluate('''() => {
        document.body.prepend(document.createElement('header'));
        window.DREAM_SESSION = {session_id: 'toolbar-fixture', workspace: '/fixture'};
        window.toolbarOriginal = document.querySelector('.ds-controls');
    }''')
    await page.add_style_tag(path=str(STATIC / 'workspace.css'))
    await page.add_script_tag(path=str(STATIC / 'deepsleep-toolbar.js'))


async def test_browser_header_moves_existing_controls_and_dispatches_the_real_buttons(board_page):
    page, api, errors = board_page
    await install_bridge(page)
    assert await page.evaluate("document.querySelector('#dream-deepsleep-header .ds-controls') === toolbarOriginal")
    await expect(page.locator('#dream-deepsleep > .ds-toolbar')).to_be_hidden()
    state = await page.evaluate('DreamDeepSleepToolbar.state()')
    # The board's own buttons. A terminal's provider, model, name and display are chosen in the New terminal dialog and
    # on each terminal now, so they are not header controls; neither is the retired Characters switch.
    assert set(state['controls']) == {'add', 'node', 'templates', 'tile', 'group', 'connections', 'refresh', 'settings', 'menu'}
    send = "(message) => DreamDeepSleepToolbar.dispatch({session_id:'toolbar-fixture',workspace:'/fixture',...message})"
    for gone in ('characters', 'layout', 'provider', 'profile', 'model', 'name'):
        assert not await page.evaluate(send, {'control': gone})
    board = page.get_by_role('button', name='Message Board: show connections and delivery activity', exact=True)
    assert await page.evaluate(send, {'control': 'connections'})
    await expect(board).to_have_attribute('aria-expanded', 'true')            # the real button was pressed
    assert not await page.evaluate(send, {'control': 'connections', 'value': 'x'})   # a button takes no value
    assert await page.evaluate(send, {'control': 'connections'})
    await expect(board).to_have_attribute('aria-expanded', 'false')
    assert await page.evaluate(send, {'control': 'add'})
    await expect(page.get_by_role('dialog', name='New terminal', exact=True)).to_be_visible()   # Add terminal asks first
    assert api.calls == []                                                    # nothing was created or sent by the header
    assert not errors


async def test_toolbar_rejects_stale_workspace_unknown_option_disabled_and_wrong_view(board_page):
    page, api, errors = board_page
    await install_bridge(page)
    for change in [{'workspace':'/other'}, {'session_id':'other'}, {'control':'shell'},
                   {'control':'provider','value':'not-a-provider'}, {'extra':'payload'}]:
        payload = {'session_id':'toolbar-fixture','workspace':'/fixture','control':'add', **change}
        assert not await page.evaluate('(payload) => DreamDeepSleepToolbar.dispatch(payload)', payload)
    await page.get_by_label('Add terminal', exact=True).evaluate('(node) => node.disabled = true')
    assert not await page.evaluate("DreamDeepSleepToolbar.dispatch({session_id:'toolbar-fixture',workspace:'/fixture',control:'add'})")
    await page.evaluate("document.documentElement.dataset.dreamView='chat'")
    await expect(page.locator('#dream-deepsleep-header')).to_be_hidden()
    assert not await page.evaluate("DreamDeepSleepToolbar.dispatch({session_id:'toolbar-fixture',workspace:'/fixture',control:'characters'})")
    assert api.calls == []
    assert not errors


async def test_native_header_source_survives_navigation_and_browser_small_width(board_page):
    page, api, errors = board_page
    await install_bridge(page)
    await page.evaluate("document.documentElement.classList.add('dream-native')")
    await expect(page.locator('#dream-deepsleep-header')).to_be_hidden()
    assert await page.evaluate("document.querySelector('#dream-deepsleep .ds-controls') === toolbarOriginal")
    assert await page.evaluate("DreamDeepSleepToolbar.dispatch({session_id:'toolbar-fixture',workspace:'/fixture',control:'group'})")
    await expect(page.get_by_role('dialog', name='Group task', exact=True)).to_be_visible()   # a dialog now (it was a panel)
    await page.get_by_role('button', name='Close group task', exact=True).click()
    await page.evaluate("document.documentElement.classList.remove('dream-native')")
    await page.set_viewport_size({'width':390,'height':844})
    await expect(page.locator('#dream-deepsleep-header')).to_be_visible()
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert api.calls == []
    assert not errors


@pytest.mark.skip(reason="a terminal's nickname is typed in the New terminal dialog, not a header control: the header "
                         "bridge has no 'name' any more; naming before launch is in test_deepsleep_launch_follow_ui.py")
async def test_terminal_name_roundtrip_bounds_and_create_payload(board_page):
    page, api, errors = board_page
    await install_bridge(page)
    name = page.get_by_label('Nickname (optional)', exact=True)
    await name.fill('Claude · Research')
    state = await page.evaluate('DreamDeepSleepToolbar.state()')
    assert state['controls']['name']['value'] == 'Claude · Research'
    assert await page.evaluate("DreamDeepSleepToolbar.dispatch({session_id:'toolbar-fixture',workspace:'/fixture',control:'name',value:'Claude · Review'})")
    await expect(name).to_have_value('Claude · Review')
    assert not await page.evaluate("DreamDeepSleepToolbar.dispatch({session_id:'toolbar-fixture',workspace:'/fixture',control:'name',value:'x'.repeat(101)})")
    assert not await page.evaluate("DreamDeepSleepToolbar.dispatch({session_id:'old',workspace:'/fixture',control:'name',value:'Stale'})")
    assert await page.evaluate("DreamDeepSleepToolbar.dispatch({session_id:'toolbar-fixture',workspace:'/fixture',control:'add'})")
    await expect(page.locator('.ds-node h2')).to_have_text('Claude · Review')
    assert next(call for call in api.calls if call['action']=='create')['title'] == 'Claude · Review'
    await expect(name).to_have_value('')
    assert not errors
