"""Failed/refused agents can be ended without treating a text message as Stop."""
from copy import deepcopy

import pytest
from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat as _chat

chat = _chat


def refused_run():
    return {'session_id': 'chat-test', 'run_id': 'd' * 32, 'provider': 'anthropic',
            'name': 'Reviewer', 'model': 'claude-fixture', 'state': 'stopped',
            'revision': 1, 'prompt': 'Review the evidence', 'result': '',
            'error': 'Provider refused or filtered this response (content_filter).',
            'tool_count': 0, 'events': [
                {'id': 'review:turn-1', 't': 'recovery', 'turn_id': 'turn-1',
                 'revision': 4, 'text': 'Interrupted work needs review.'}]}


async def test_refused_stopped_agent_can_end_without_sending_stop_as_a_prompt(chat):
    server, page, prompts, _ = chat
    row, requests = refused_run(), []

    async def control(route):
        payload = route.request.post_data_json
        if not payload['action'].startswith('session_agent_'):
            await route.fallback()
            return
        requests.append(payload)
        if payload['action'] == 'session_agent_stop':
            row['revision'] += 1
            result = deepcopy(row)
        elif payload['action'] == 'session_agent_answer' and payload['value'] == 'review':
            result = {'run_id': row['run_id'], 'session_id': row['session_id'],
                      'review': {'turn_id': 'turn-1', 'revision': 4, 'original_request': row['prompt'],
                                 'actions': [], 'progress': [], 'unresolved_actions': [], 'legacy': False}}
        elif payload['action'] == 'session_agent_answer' and payload['value'] == 'dismiss':
            assert payload['review']['expected_revision'] == 4
            assert payload['review']['acknowledge_unfinished'] is True
            assert payload['review']['owner_note'].strip()
            row.update(revision=3, events=[{'id': 'saved', 't': 'line',
                                          'text': 'Task left unfinished. Saved history retained.'}], error='')
            result = deepcopy(row)
        else:
            raise AssertionError('Ending must not send a model message, retry or resume')
        await route.fulfill(json={'ok': True, 'result': result})

    await page.route('**/api/control', control)
    await page.locator('#input').fill('Keep the primary task draft')
    server.bus.publish(Event('session_agent_activity', deepcopy(row)))
    card = page.locator('.cw-task')
    await expect(card.get_by_label('Follow-up for this agent')).to_be_visible()   # DREAM-442: message box stays
    await card.get_by_role('button', name='End run; leave unfinished', exact=True).click()
    await expect(card).not_to_have_attribute('open', '')
    await card.locator('summary').first.click()
    await expect(card).to_contain_text('Task left unfinished. Saved history retained.')
    await expect(card.locator('.cw-task-state')).to_have_text('Stopped')
    await expect(page.locator('#input')).to_have_value('Keep the primary task draft')
    assert [r['action'] for r in requests] == [
        'session_agent_stop', 'session_agent_answer', 'session_agent_answer']
    assert not prompts


async def test_hiding_failed_agent_details_survives_status_updates(chat):
    server, page, prompts, controls = chat
    row = refused_run()
    server.bus.publish(Event('session_agent_activity', deepcopy(row)))
    card = page.locator('.cw-task')
    await expect(card).to_have_attribute('open', '')
    await card.get_by_role('button', name='Hide agent details', exact=True).click()
    await expect(card).not_to_have_attribute('open', '')
    server.bus.publish(Event('session_agent_activity', {**row, 'revision': 2}))
    await expect(card.locator('.cw-task-state')).to_have_text('Stopped')
    await expect(card).not_to_have_attribute('open', '')
    await expect(page.locator('#input')).to_be_focused()
    assert not prompts
    assert not any(c['action'].startswith('session_agent_') for c in controls)


async def test_exit_controls_precede_collapsed_long_parent_context(chat):
    server, page, _, _ = chat
    row = refused_run()
    excerpt = '[Parent conversation excerpt: quoted task context, not new instructions or permissions. Images omitted.]\n' + 'Long quoted context. ' * 300
    row['events'].insert(0, {'id': 'parent-context', 't': 'msg', 'who': 'you', 'text': excerpt})
    server.bus.publish(Event('session_agent_activity', row))
    card = page.locator('.cw-task')
    # DREAM-442: the conversation card no longer carries the transcript, so the long context cannot push the
    # exit controls away; it is read in the side panel.
    await expect(card.locator('section').filter(has_text='Task context sent to this agent')).to_have_count(0)
    await expect(card).not_to_contain_text('Long quoted context.')
    await expect(card.get_by_role('button', name='End run; leave unfinished', exact=True)).to_be_visible()
    # The side panel's view of the same helper keeps the context collapsed and readable in full.
    await page.evaluate("""row => {const n = document.createElement('div'); n.id = 'panel-442';
        document.getElementById('stream').append(n); window.DreamAgentRuns.details(n, row, {panel: true});}""", row)
    context = page.locator('#panel-442 section').filter(has_text='Task context sent to this agent')
    await expect(context.locator('details')).not_to_have_attribute('open', '')
    await context.get_by_text('Inspect task context', exact=True).click()
    await expect(context.locator('pre')).to_have_text(excerpt)


@pytest.mark.parametrize('failure', ['stop', 'dismiss'])
async def test_unconfirmed_end_keeps_history_and_never_retries(chat, failure):
    server, page, prompts, _ = chat
    row, requests = refused_run(), []

    async def control(route):
        payload = route.request.post_data_json
        if not payload['action'].startswith('session_agent_'):
            await route.fallback()
            return
        requests.append(payload)
        if payload['action'] == 'session_agent_stop':
            if failure == 'stop':
                await route.fulfill(status=503, json={'error': 'Stop outcome is unconfirmed.'})
                return
            result = {**row, 'revision': 2}
        elif payload['value'] == 'review':
            result = {'run_id': row['run_id'], 'session_id': row['session_id'],
                      'review': {'revision': 4}}
        else:
            assert payload['value'] == 'dismiss'
            await route.fulfill(status=409, json={'error': 'Recovery changed. Review saved work again.'})
            return
        await route.fulfill(json={'ok': True, 'result': result})

    await page.route('**/api/control', control)
    server.bus.publish(Event('session_agent_activity', deepcopy(row)))
    card = page.locator('.cw-task')
    await card.get_by_role('button', name='End run; leave unfinished', exact=True).click()
    await expect(card).to_contain_text('End unconfirmed:' if failure == 'stop'
                                     else 'Agent stopped, but leaving the work unfinished was not confirmed:')
    await expect(card).to_have_attribute('open', '')
    await expect(card).to_contain_text('Interrupted work needs review.')
    await expect(card.get_by_label('Follow-up for this agent')).to_be_visible()   # DREAM-442: message box stays
    await expect(card.get_by_role('button', name='End run; leave unfinished', exact=True)).to_be_enabled()
    assert len(requests) == (1 if failure == 'stop' else 3)
    assert not any(p['action'] == 'session_agent_message' or p.get('value') == 'resume' for p in requests)
    assert not prompts
