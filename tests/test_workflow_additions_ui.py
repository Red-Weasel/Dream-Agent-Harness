"""Owner workflow browser journeys using actual shipped assets, without inference."""
import asyncio
from copy import deepcopy

from playwright.async_api import expect
from test_desktop_chat import chat  # noqa: F401


async def workflow_fixture(page):
    calls, settings = [], {'holds': {}, 'fail': set(), 'received': {}}
    side = {'session_id': 'chat-test', 'state': 'idle', 'supported': True,
            'provider': 'fixture', 'model': 'existing-lead', 'cached_tokens': None}
    points = {'session_id': 'chat-test', 'supported': True, 'can_undo': False,
              'points': [{'id': 'point-1', 'preview': 'First requirement'},
                         {'id': 'point-2', 'preview': 'Later correction'}]}
    report = {'session_id': 'chat-test', 'model': 'existing-lead',
              'prompt': {'layers': [{'source': 'base', 'chars': 350, 'tokens_estimated': 100}],
                         'latest_request': {'provider_prompt_tokens': None}},
              'skills': {'never_observed': ['review-fixture'], 'note': 'No activation observed in bounded history.'},
              'hooks': {'rows': [{'id': 'before-tool', 'timed_count': 2, 'total_duration_s': 0.25}],
                        'note': 'Older runs without timing remain unknown.'},
              'duplicates': {'matches': [{'tool': 'read_file', 'text': 'Read paths relative to the workspace.'}],
                             'note': 'Exact sentence matches only.'}}

    async def route(request):
        body = request.request.post_data_json
        action = body.get('action', '')
        if not (action.startswith(('btw_', 'conversation_')) or action == 'checkup'):
            await request.fallback()
            return
        calls.append(body)
        settings['received'].setdefault(action, asyncio.Event()).set()
        if action == 'btw_start':
            side.update(state='running', question=body['question'], answer='')
        elif action == 'btw_cancel':
            side.update(state='cancelled')
        elif action == 'btw_clear':
            side.update(state='idle', question='', answer='', cached_tokens=None)
        if action.startswith('btw_'):
            result = deepcopy(side)
        elif action == 'checkup':
            result = deepcopy(report)
        elif action == 'conversation_points':
            result = deepcopy(points)
        elif action == 'conversation_preview':
            result = {'session_id': points['session_id'], 'plan_id': 'exact-plan',
                      'summary': 'Keep the owner correction. Tests have not run.\nNo files changed.'}
        elif action == 'conversation_apply':
            points['can_undo'] = True
            result = {'session_id': points['session_id'], 'can_undo': True}
        else:
            points['can_undo'] = False
            result = {'session_id': points['session_id'], 'can_undo': False}
        held = settings['holds'].get(action)
        if held:
            await held.wait()
        if action in settings['fail']:
            await request.fulfill(status=503, json={'error': 'Fixture service unavailable. Refresh and retry.'})
        else:
            await request.fulfill(json={'ok': True, 'result': result})

    await page.route('**/api/control', route)
    # These must come from index.html. Injection would hide packaging failures.
    await expect(page.locator('#ct-tab-btw')).to_have_count(1)
    assert await page.locator('script[src="/assets/workflow-additions.js"]').count() == 1
    assert await page.locator('link[href="/assets/workflow-additions.css"]').count() == 1
    return calls, settings, side, points, report


async def test_btw_main_composer_bypasses_lead_and_reports_cache(chat):
    _, page, prompts, _ = chat
    await page.set_viewport_size({'width': 1440, 'height': 1000})
    calls, _, side, _, _ = await workflow_fixture(page)
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    transcript = await page.locator('#stream').inner_text()
    await page.locator('#input').fill('/btw Why did this condition change?')
    await page.locator('#send').click()
    await expect(page.locator('#quick-btw .qa-status')).to_have_text('running')
    await expect(page.locator('#input')).to_have_value('')
    await expect(page.locator('#stat')).to_have_text('Ready')
    assert await page.locator('#stream').inner_text() == transcript
    assert prompts == []
    assert [c for c in calls if c['action'] == 'btw_start'] == [
        {'action': 'btw_start', 'question': 'Why did this condition change?', 'session_id': 'chat-test'}]
    side.update(state='completed', answer='The owner corrected the boundary.', cached_tokens=None)
    await expect(page.locator('#quick-btw .qa-answer')).to_have_text(side['answer'])
    await expect(page.locator('#quick-btw')).to_contain_text('Cache reuse has not been reported.')
    side['cached_tokens'] = 2048
    await page.get_by_role('button', name='Refresh side question', exact=True).click()
    await expect(page.locator('#quick-btw')).to_contain_text('2,048 cached prompt tokens')
    await page.screenshot(path='/tmp/dream339-tools-btw-1440.png')
    assert prompts == []
    assert await page.locator('#stream').inner_text() == transcript


async def test_btw_mobile_safe_text_cancel_clear_and_keyboard(chat):
    _, page, prompts, _ = chat
    await page.set_viewport_size({'width': 390, 'height': 844})
    calls, _, side, _, _ = await workflow_fixture(page)
    side.update(state='completed', question='Long question ' * 20,
                answer='<script>window.bad=1</script><img src=x onerror=alert(1)>' + 'longword' * 80)
    await page.evaluate("DreamToolsDock.open('btw')")
    await expect(page.locator('#quick-btw .qa-answer')).to_have_text(side['answer'])
    assert await page.locator('#quick-btw script,#quick-btw img').count() == 0
    assert await page.locator('#chat-tools-dock').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    await page.screenshot(path='/tmp/dream339-tools-btw-390.png')
    await page.locator('#quick-btw .qa-answer').scroll_into_view_if_needed()
    await page.screenshot(path='/tmp/dream339-tools-btw-answer-390.png')
    side['state'] = 'running'
    await page.get_by_role('button', name='Refresh side question', exact=True).click()
    await page.get_by_role('button', name='Cancel side question', exact=True).click()
    await expect(page.locator('#quick-btw .qa-status')).to_have_text('cancelled')
    await page.get_by_role('button', name='Clear side question', exact=True).click()
    await expect(page.locator('#quick-btw .qa-answer')).to_be_empty()
    await expect(page.locator('#quick-btw .qa-question')).to_be_empty()
    await page.get_by_label('Your side question', exact=True).focus()
    await page.keyboard.press('Escape')
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    await expect(page.locator('#cw-tools-toggle')).to_be_focused()
    assert {'btw_cancel', 'btw_clear'} <= {c['action'] for c in calls}
    assert prompts == []


async def test_btw_stale_session_result_and_service_error(chat):
    _, page, prompts, _ = chat
    _, settings, side, _, _ = await workflow_fixture(page)
    hold = settings['holds']['btw_status'] = asyncio.Event()
    side.update(state='completed', answer='OLD PRIVATE ANSWER')
    await page.evaluate("DreamToolsDock.open('btw')")
    await asyncio.wait_for(settings['received'].setdefault('btw_status', asyncio.Event()).wait(), 3)
    await page.evaluate("DREAM_SESSION={...DREAM_SESSION,session_id:'replacement'};window.dispatchEvent(new Event('dream:session'))")
    hold.set()
    settings['holds'].clear()
    side.update(session_id='replacement', state='idle', answer='')
    await page.get_by_role('button', name='Refresh side question', exact=True).click()
    await expect(page.locator('#quick-btw .qa-status')).to_have_text('idle')
    await expect(page.locator('#quick-btw .qa-answer')).to_be_empty()
    settings['fail'].add('btw_start')
    await page.get_by_label('Your side question', exact=True).fill('Keep this question')
    await page.get_by_role('button', name='Ask side question', exact=True).click()
    await expect(page.locator('#quick-btw .qa-status')).to_contain_text('Fixture service unavailable')
    await expect(page.get_by_label('Your side question', exact=True)).to_have_value('Keep this question')
    await page.screenshot(path='/tmp/dream339-tools-service-error.png')
    assert prompts == []


async def test_checkup_read_only_structured_observed_and_unknown(chat):
    _, page, prompts, _ = chat
    await page.set_viewport_size({'width': 1440, 'height': 1000})
    calls, _, _, _, report = await workflow_fixture(page)
    report['skills']['never_observed'].append('<img src=x onerror=alert(1)>')
    await page.evaluate("postPrompt('/checkup')")
    pane = page.locator('#quick-checkup')
    await expect(pane).to_contain_text('Latest provider prompt count: Unknown')
    await expect(pane).to_contain_text('100')
    await expect(pane).to_contain_text('0.25')
    await expect(pane).to_contain_text('before-tool')
    await expect(pane).to_contain_text('Older runs without timing remain unknown.')
    await pane.get_by_text('read_file', exact=True).click()
    await expect(pane).to_contain_text('Read paths relative to the workspace.')
    assert await pane.locator('img').count() == 0
    assert [c['action'] for c in calls] == ['checkup']
    assert prompts == []
    await page.screenshot(path='/tmp/dream339-tools-checkup-1440.png')
    await page.set_viewport_size({'width': 390, 'height': 844})
    assert await page.locator('#chat-tools-dock').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    await page.screenshot(path='/tmp/dream339-tools-checkup-390.png')
    await pane.get_by_text('before-tool', exact=True).scroll_into_view_if_needed()
    await page.screenshot(path='/tmp/dream339-tools-checkup-hook-390.png')


async def test_conversation_hidden_and_never_requests_context_on_open(chat):
    _, page, prompts, _ = chat
    calls, _, _, _, _ = await workflow_fixture(page)
    await page.get_by_role('button', name='Tools', exact=True).click()
    await expect(page.get_by_role('tab', name='Conversation', exact=True)).to_have_count(0)
    await expect(page.locator('#quick-conversation')).to_have_count(0)
    await page.evaluate("DreamToolsDock.open('conversation')")
    await expect(page.locator('#ct-tab-agents')).to_have_attribute('aria-selected', 'true')
    assert not any(c['action'].startswith('conversation_') for c in calls)
    assert prompts == []


async def test_btw_old_status_cannot_override_new_running_question(chat):
    _, page, prompts, _ = chat
    _, settings, _, _, _ = await workflow_fixture(page)
    held = settings['holds']['btw_status'] = asyncio.Event()
    await page.evaluate("DreamToolsDock.open('btw')")
    await asyncio.wait_for(settings['received'].setdefault('btw_status', asyncio.Event()).wait(), 3)
    await page.get_by_label('Your side question', exact=True).fill('New question')
    await page.get_by_role('button', name='Ask side question', exact=True).click()
    await expect(page.locator('#quick-btw .qa-status')).to_have_text('running')
    async with page.expect_event('requestfinished', predicate=lambda r: r.url.endswith('/api/control')
                                and r.post_data_json.get('action') == 'btw_status'):
        held.set()
    await page.evaluate('()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
    await expect(page.get_by_role('button', name='Cancel side question', exact=True)).to_be_enabled()
    await expect(page.get_by_role('button', name='Ask side question', exact=True)).to_be_disabled()
    await expect(page.locator('#quick-btw .qa-status')).to_have_text('running')
    assert prompts == []


async def test_btw_during_lead_turn_does_not_queue_or_clear_busy_state(chat):
    from dream.core.backends.base import Event
    srv, page, prompts, _ = chat
    calls, _, _, _, _ = await workflow_fixture(page)
    srv.bus.publish(Event('turn_start', {}))
    await expect(page.get_by_role('button', name='Stop', exact=True)).to_be_visible()
    before = await page.locator('#stream').inner_text()
    status = await page.locator('#stat').inner_text()
    await page.locator('#input').fill('/btw What does this abbreviation mean?')
    await page.locator('#send').click()
    await expect(page.locator('#quick-btw .qa-status')).to_have_text('running')
    await expect(page.get_by_role('button', name='Stop', exact=True)).to_be_visible()
    await expect(page.locator('#stat')).to_have_text(status)
    assert await page.locator('#stream').inner_text() == before
    assert prompts == []
    assert any(c['action'] == 'btw_start' for c in calls)
