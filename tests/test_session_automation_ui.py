"""Session automation dock journeys with HTTP fixtures, never inference."""
import asyncio
import copy
import time

from playwright.async_api import expect
from test_desktop_chat import chat  # noqa: F401


def automation_state():
    return {'session_id': 'chat-test', 'available': True, 'disabled': False,
            'jobs': [{'id': 'a7b03f91', 'mode': 'fixed', 'prompt': 'Check the local build result',
                      'interval_seconds': 420, 'next_at': time.time() + 420, 'status': 'scheduled'},
                     {'id': 'bc14f213', 'mode': 'dynamic', 'prompt': 'Watch the current task',
                      'status': 'waiting', 'reason': 'Waiting for the next check-in'}],
            'goal': {'state': 'active', 'condition': 'All selected tests pass', 'turns': 3, 'turns_evaluated': 2,
                     'tokens': 1420, 'elapsed_s': 125, 'model': 'fixture-evaluator',
                     'reason': 'Two checks still need evidence.'}}


async def fixture(page, state=None):
    state = state or automation_state()
    calls, settings = [], {'fail': False, 'hold': None}
    async def route(request):
        payload = request.request.post_data_json
        if not payload.get('action', '').startswith('automation_'):
            await request.fallback()
            return
        calls.append(payload)
        if settings['fail']:
            await request.fulfill(status=503, json={'error': 'Session service is unavailable.'})
            return
        snapshot = copy.deepcopy(state)
        if settings['hold']:
            await settings['hold'].wait()
        action = payload['action']
        if action == 'automation_pause_goal':
            state['goal']['state'] = 'paused'
        elif action == 'automation_resume_goal':
            state['goal']['state'] = 'active'
        elif action == 'automation_clear_goal':
            state['goal'] = None
        elif action == 'automation_delete':
            state['jobs'] = [job for job in state['jobs'] if job['id'] != payload['id']]
        elif action == 'automation_cancel_dynamic':
            state['jobs'] = [job for job in state['jobs'] if job['mode'] != 'dynamic']
        elif action == 'automation_stop_all':
            state['goal']['state'] = 'paused'
            state['jobs'] = []
        await request.fulfill(json={'ok': True, 'result': snapshot if settings['hold'] else copy.deepcopy(state)})
    await page.route('**/api/control', route)
    if not await page.evaluate("!!document.querySelector('#ct-tab-automation')"):
        await page.add_style_tag(url='/assets/session-automation.css')
        await page.add_script_tag(url='/assets/session-automation.js')
    return state, calls, settings


async def open_panel(page):
    await page.evaluate("DreamToolsDock.open('automation')")
    await expect(page.locator('#session-automation')).to_be_visible()


async def test_goal_pause_resume_and_loop_stop_are_session_bound(chat):
    _, page, prompts, _ = chat
    await page.set_viewport_size({'width': 1440, 'height': 1000})
    _, calls, _ = await fixture(page)
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    assert not calls
    await open_panel(page)
    await expect(page.locator('.sa-condition').first).to_have_text('All selected tests pass')
    await expect(page.locator('.sa-goal')).to_contain_text('fixture-evaluator')
    await page.get_by_role('button', name='Pause goal', exact=True).click()
    await expect(page.get_by_role('button', name='Resume goal', exact=True)).to_be_enabled()
    await page.get_by_role('button', name='Resume goal', exact=True).click()
    await expect(page.locator('.sa-state')).to_have_text('active')
    await page.locator('.sa-job').first.get_by_role('button', name='Delete loop').click()
    await expect(page.locator('.sa-job')).to_have_count(1)
    await page.locator('#ct-content').evaluate('n=>n.scrollTop=0')
    await page.screenshot(path='/tmp/dream338-automation-1440.png')
    await page.get_by_role('button', name='Stop future runs', exact=True).click()
    await expect(page.locator('.sa-state')).to_have_text('paused')
    await expect(page.locator('.sa-loops')).to_contain_text('No loops are scheduled')
    assert all(p['session_id'] == 'chat-test' for p in calls)
    assert [p['action'] for p in calls] == ['automation_status', 'automation_pause_goal', 'automation_resume_goal', 'automation_delete', 'automation_stop_all']
    assert not prompts


async def test_mobile_keyboard_empty_disabled_and_safe_text(chat):
    _, page, prompts, _ = chat
    state = automation_state()
    state['goal']['condition'] = '<img src=x onerror="window.injected=true">' + ' longword' * 30
    state['disabled'] = True
    await fixture(page, state)
    await page.set_viewport_size({'width': 390, 'height': 844})
    await open_panel(page)
    await expect(page.get_by_role('tab', name='Automation', exact=True)).to_be_focused()
    await expect(page.get_by_role('button', name='Stop future runs', exact=True)).to_be_enabled()
    await expect(page.locator('.sa-condition').first).to_have_text(state['goal']['condition'])
    assert not await page.evaluate('Boolean(window.injected)')
    assert not await page.locator('#session-automation img').count()
    assert await page.locator('#chat-tools-dock').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    await page.locator('.sa-goal').scroll_into_view_if_needed()
    await page.screenshot(path='/tmp/dream338-automation-390-long.png')
    await page.get_by_role('tab', name='Automation', exact=True).focus()
    await page.keyboard.press('Home')
    await expect(page.get_by_role('tab', name='Dream Agents', exact=True)).to_be_focused()
    await page.keyboard.press('End')
    await expect(page.locator('#chat-tools-dock [role=tab]').last).to_be_focused()
    await page.keyboard.press('Escape')
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    await expect(page.locator('#cw-tools-toggle')).to_be_focused()
    assert not prompts


async def test_error_disables_mutations_and_retry_recovers(chat):
    _, page, _, _ = chat
    _, calls, settings = await fixture(page)
    await open_panel(page)
    await expect(page.get_by_role('button', name='Pause goal', exact=True)).to_be_enabled()
    settings['fail'] = True
    await page.get_by_role('button', name='Pause goal', exact=True).click()
    await expect(page.locator('.sa-status')).to_have_text('Session service is unavailable.')
    await expect(page.get_by_role('button', name='Pause goal', exact=True)).to_be_disabled()
    await expect(page.get_by_role('button', name='Refresh status', exact=True)).to_be_enabled()
    await page.screenshot(path='/tmp/dream338-automation-error.png')
    settings['fail'] = False
    await page.get_by_role('button', name='Refresh status', exact=True).click()
    await expect(page.get_by_role('button', name='Pause goal', exact=True)).to_be_enabled()
    assert len(calls) == 3
    await page.set_viewport_size({'width': 390, 'height': 844})
    await page.locator('.sa-goal').scroll_into_view_if_needed()
    await page.screenshot(path='/tmp/dream338-automation-390.png')


async def test_session_change_discards_delayed_status_and_stops_hidden_polling(chat):
    _, page, _, _ = chat
    state, calls, settings = await fixture(page)
    settings['hold'] = asyncio.Event()
    await open_panel(page)
    await expect(page.locator('.sa-status')).to_contain_text('Reading')
    await page.evaluate("DREAM_SESSION={...DREAM_SESSION,session_id:'replacement'};window.dispatchEvent(new Event('dream:session'))")
    state['session_id'] = 'replacement'
    state['goal'] = None
    state['jobs'] = []
    held = settings['hold']
    settings['hold'] = None
    held.set()
    await page.get_by_role('button', name='Refresh status', exact=True).click()
    await expect(page.locator('.sa-goal')).to_contain_text('No goal is set')
    await expect(page.locator('.sa-condition')).to_have_count(0)
    await page.evaluate("DreamToolsDock.close()")
    count = len(calls)
    await page.clock.install()
    await page.clock.fast_forward(15000)
    assert len(calls) == count


async def test_poll_only_visible_and_cancel_dynamic_keeps_fixed_job(chat):
    _, page, prompts, _ = chat
    _, calls, _ = await fixture(page)
    await page.clock.install()
    await open_panel(page)
    await expect(page.locator('.sa-job')).to_have_count(2)
    await page.get_by_role('button', name='Cancel pending self-paced loops').click()
    await expect(page.locator('.sa-job')).to_have_count(1)
    await expect(page.locator('.sa-job')).to_contain_text('a7b03f91')
    count = len(calls)
    await page.clock.fast_forward(6000)
    await expect(page.locator('.sa-status')).to_have_text('')
    assert len(calls) > count
    await page.get_by_role('tab', name='Metrics', exact=True).click()
    count = len(calls)
    await page.clock.fast_forward(15000)
    assert len(calls) == count
    assert not prompts


async def test_goal_disabled_prevents_resume_but_preserves_clear(chat):
    _, page, prompts, _ = chat
    state = automation_state()
    state['disabled'] = True
    state['goals_disabled'] = True
    state['goal']['state'] = 'paused'
    _, calls, _ = await fixture(page, state)
    await open_panel(page)
    await expect(page.get_by_role('button', name='Resume goal', exact=True)).to_be_disabled()
    await expect(page.get_by_role('button', name='Stop future runs', exact=True)).to_be_enabled()
    await page.get_by_role('button', name='Clear goal', exact=True).click()
    await expect(page.locator('.sa-goal')).to_contain_text('No goal is set')
    assert calls[-1]['action'] == 'automation_clear_goal'
    assert not prompts
