"""Visible context recovery journeys with inert control responses, no model calls."""
import asyncio
from pathlib import Path

import pytest
from playwright.async_api import expect
from dream.core.backends.base import Event
from test_context_rewrite_ui import rewrite_ui, controls


@pytest.fixture
async def recovery_ui(rewrite_ui):
    server, page, state, writes, failures, pauses, errors = rewrite_ui
    calls, recovery_failures, waits = [], [], []

    async def route(r):
        payload = r.request.post_data_json
        if payload.get('action') != 'session_recovery':
            await r.fallback()
            return
        assert r.request.headers['x-dream-token'] == server.token
        calls.append(payload)
        if waits:
            await waits[0].wait()
        if recovery_failures:
            await r.fulfill(status=409, json={'error': recovery_failures[0]})
            return
        result = {'notices': ['Working context ' + payload['operation'] + ' completed.']}
        if payload['operation'] == 'reset':
            result['history'] = {'events': [], 'trimmed': False}
            server.bus.publish(Event('history', result['history']))
        server.bus.publish(Event('context_budget', {'input_tokens': 11000, 'window': 225000,
                                                   'estimated': True, 'method': 'fixture working estimate'}))
        await r.fulfill(json={'ok': True, 'result': result})

    await page.route('**/api/control', route)
    return page, state, writes, calls, recovery_failures, waits, errors


@pytest.mark.parametrize('operation', ['compact', 'reset'])
async def test_recovery_context_budget_event_refreshes_actual_chip(recovery_ui, rewrite_ui, operation):
    page, _, writes, calls, _, _, errors = recovery_ui
    server = rewrite_ui[0]
    prompts = []
    page.on('request', lambda request: prompts.append(request.url) if '/api/prompt' in request.url else None)
    server.bus.publish(Event('stats', {'prompt_tokens': 200000, 'window': 225000}))
    await expect(page.locator('#cw-context')).to_have_text('ctx 88.9%')
    await page.locator('#ctx-' + ('compact-now' if operation == 'compact' else 'reset-now')).click()
    if operation == 'reset':
        await page.get_by_role('button', name='Reset working context').click()
    await expect(page.locator('#cw-context')).to_have_text('ctx ~4.9%')
    await expect(page.locator('#cw-context')).to_have_attribute('title', 'Estimated working context: 11,000 / 225,000 tokens · fixture working estimate · open context inspector')
    assert len(calls) == 1 and writes == [] and prompts == [] and errors == []


async def test_manual_rewrite_response_refreshes_chip_without_model_stats(recovery_ui):
    page, state, _, _, _, _, errors = recovery_ui
    await page.locator('#ctx-rewrite').click()
    await page.locator('#ctx-rewrite').click()
    assert state['schedule'] == 'manual'
    prompts = []
    page.on('request', lambda request: prompts.append(request.url) if '/api/prompt' in request.url else None)

    async def review_result(r):
        payload = r.request.post_data_json
        if payload.get('action') == 'context_management' and payload.get('op') == 'review':
            state.update(available=True, tokens=11000, window=225000)
            await r.fulfill(json={'ok': True, 'result': {**state, 'maintenance': {'state': 'idle', 'result': 'rewritten'}}})
        else:
            await r.fallback()

    await page.route('**/api/control', review_result)
    await page.locator('#ctx-review-now').click()
    await expect(page.locator('#cw-context')).to_have_text('ctx ~4.9%')
    await expect(page.locator('#cw-context')).to_have_attribute('title', 'Estimated working context: 11,000 / 225,000 tokens · current working context estimate · open context inspector')
    await expect(page.locator('#ctx-rewrite-feedback')).to_contain_text('completed: rewritten')
    assert prompts == [] and errors == []


async def test_visible_compact_and_rewrite_send_session_bound_controls(recovery_ui):
    page, state, writes, calls, _, waits, errors = recovery_ui
    await page.locator('#input').fill('Keep my next task')
    wait = asyncio.Event()
    waits.append(wait)
    await page.get_by_role('button', name='Compact', exact=True).click()
    await expect(page.locator('#ctx-compact-now')).to_be_disabled()
    await expect(page.locator('#ctx-review-now')).to_be_disabled()
    await expect(page.locator('#ctx-reset-now')).to_be_disabled()
    assert calls == [{'action': 'session_recovery', 'operation': 'compact', 'argument': '', 'session_id': state['session_id']}]
    wait.set()
    await expect(page.locator('#ctx-rewrite-feedback')).to_contain_text('compact completed')
    await expect(page.locator('#input')).to_have_value('Keep my next task')
    await page.locator('#ctx-rewrite').click()  # Enable Auto before requesting a model review.
    await page.get_by_role('button', name='Rewrite', exact=True).click()
    await expect(page.locator('#ctx-rewrite-feedback')).to_contain_text('no change')
    assert writes[-1] == {'action': 'context_management', 'op': 'review', 'session_id': state['session_id']}
    await expect(page.locator('#input')).to_have_value('Keep my next task')
    assert errors == []


async def test_rewrite_off_guidance_keeps_local_recovery_available(recovery_ui):
    page, state, writes, calls, _, _, errors = recovery_ui
    assert state['mode'] == 'off'
    await expect(page.locator('#ctx-review-now')).to_be_disabled()
    await expect(page.locator('#ctx-rewrite-action-help')).to_contain_text('Choose Auto or Manual')
    await expect(page.locator('#ctx-compact-now')).to_be_enabled()
    await expect(page.locator('#ctx-reset-now')).to_be_enabled()
    assert writes == [] and calls == []
    await page.locator('#ctx-rewrite').click()
    await expect(page.locator('#ctx-review-now')).to_be_enabled()
    await expect(page.locator('#ctx-rewrite-action-help')).to_be_hidden()
    assert errors == []


@pytest.mark.parametrize('result', ['unavailable', 'failed'])
async def test_rewrite_backend_failure_is_not_reported_as_success(recovery_ui, result):
    page, state, _, _, _, _, errors = recovery_ui
    await page.locator('#ctx-rewrite').click()

    async def fail_review(r):
        payload = r.request.post_data_json
        if payload.get('action') == 'context_management' and payload.get('op') == 'review':
            # A supported session can still be unable to review: HTTP success
            # carries a maintenance failure, rather than a rewritten context.
            await r.fulfill(json={'ok': True, 'result': {**state, 'maintenance': {
                'state': 'idle', 'result': result, 'error': 'Context rewriting requires an enabled context owner.'}}})
        else:
            await r.fallback()

    await page.route('**/api/control', fail_review)
    await page.locator('#ctx-review-now').click()
    feedback = page.locator('#ctx-rewrite-feedback')
    await expect(feedback).to_have_text('Context rewriting requires an enabled context owner.')
    await expect(feedback).to_have_attribute('data-error', 'true')
    await expect(page.locator('#ctx-review-now')).to_be_enabled()
    assert errors == []


@pytest.mark.parametrize('width,height', [(1440, 1000), (390, 844)])
async def test_reset_confirmation_keyboard_draft_and_mobile(recovery_ui, width, height):
    page, state, _, calls, _, _, errors = recovery_ui
    await page.set_viewport_size({'width': width, 'height': height})
    await page.locator('#input').fill('Unsent plan stays')
    for name in ['Compact', 'Rewrite', 'Clear ctx']:
        await expect(page.get_by_role('button', name=name, exact=True)).to_be_in_viewport()
    await page.locator('#ctx-reset-now').focus()
    await page.keyboard.press('Enter')
    dialog = page.get_by_role('dialog', name='Reset context?')
    await expect(dialog).to_be_visible()
    await expect(dialog).to_contain_text('Saved conversation history and project files remain')
    await expect(dialog.get_by_role('button', name='Cancel', exact=True)).to_be_focused()
    await page.keyboard.press('Escape')
    await expect(dialog).to_have_count(0)
    await expect(page.locator('#ctx-reset-now')).to_be_focused()
    assert calls == []
    await expect(page.locator('#input')).to_have_value('Unsent plan stays')
    await page.locator('#ctx-reset-now').click()
    assert await dialog.evaluate('e => e.scrollWidth <= e.clientWidth + 1')
    out = Path('/tmp/dream421-context-actions')
    out.mkdir(exist_ok=True)
    await page.screenshot(path=str(out / f'reset-{width}.png'))
    await dialog.get_by_role('button', name='Reset working context').click()
    await expect(page.locator('#ctx-rewrite-feedback')).to_contain_text('reset completed')
    assert calls == [{'action': 'session_recovery', 'operation': 'reset', 'argument': '', 'session_id': state['session_id']}]
    await expect(page.locator('#input')).to_have_value('Unsent plan stays')
    await page.screenshot(path=str(out / f'actions-{width}.png'))
    assert errors == []


async def test_recovery_failure_can_retry_and_old_session_result_is_ignored(recovery_ui):
    page, state, _, calls, failures, waits, errors = recovery_ui
    failures.append('Context is busy. Stop the turn first.')
    await page.locator('#ctx-compact-now').click()
    await expect(page.locator('#ctx-rewrite-feedback')).to_contain_text('Stop the turn first')
    await expect(page.locator('#ctx-compact-now')).to_be_enabled()
    failures.clear()
    wait = asyncio.Event()
    waits.append(wait)
    await page.locator('#ctx-compact-now').click()
    await expect(page.locator('#ctx-compact-now')).to_be_disabled()
    state['session_id'] = 'new-context-owner'
    await page.evaluate("""window.DREAM_SESSION={...window.DREAM_SESSION, session_id:'new-context-owner'};
      window.dispatchEvent(new CustomEvent('dream:session'));""")
    await expect(page.locator('#ctx-compact-now')).to_be_enabled()
    async with page.expect_response(lambda response: response.url.endswith('/api/control') and response.request.post_data_json.get('action') == 'session_recovery'):
        wait.set()
    await expect(page.locator('#ctx-rewrite-feedback')).to_be_hidden()
    await page.locator('#ctx-reset-now').click()
    state['session_id'] = 'third-context-owner'
    await page.evaluate("""window.DREAM_SESSION={...window.DREAM_SESSION, session_id:'third-context-owner'};
      window.dispatchEvent(new CustomEvent('dream:session'));""")
    await expect(page.get_by_role('dialog', name='Reset context?')).to_have_count(0)
    assert len(calls) == 2 and errors == []
