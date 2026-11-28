"""DREAM-442: helpers are listed with plain status and Stop, one conversation shows at a time, a strip above the
composer keeps Stop in reach, and a helper's transcript no longer fills the main conversation."""
import os
from copy import deepcopy

from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat as _chat

chat = _chat
SHOTS = os.environ.get('DREAM_442_SHOTS')


def helper(letter, state, task, **extra):
    events = [{'id': letter + 'u', 't': 'msg', 'who': 'you', 'text': task},
              *({'id': f'{letter}{i}', 't': 'tool', 'text': 'Ran a command', 'tool_name': 'run_bash',
                 'failed': False, 'status': 'done', 'input': 'ls -la', 'result': 'ok'} for i in range(6)),
              {'id': letter + 'r', 't': 'msg', 'who': 'bot', 'text': f'Reply from helper {letter}.'}]
    return {'session_id': 'chat-test', 'run_id': letter * 32, 'provider': 'anthropic', 'name': 'General purpose',
            'model': 'claude-sonnet-5-5', 'state': state, 'revision': 1, 'prompt': task, 'result': '',
            'error': '', 'tool_count': 6, 'events': events, **extra}


async def fixture(page, rows, requests):
    state = {'version': 1, 'revision': 1, 'session_id': 'chat-test', 'available': True, 'definitions': [],
             'templates': [{'id': 'general', 'name': 'General purpose', 'description': 'Mixed tasks.',
                            'instructions': 'Plan, act, check.'}],
             'runs': rows, 'choices': [{'key': 'anthropic', 'label': 'Claude · Anthropic', 'available': True}]}

    async def agents(route):
        await route.fulfill(json=deepcopy(state))

    async def control(route):
        payload = route.request.post_data_json
        if not payload.get('action', '').startswith('session_agent_'):
            await route.fallback()
            return
        requests.append(payload)
        row = next(r for r in rows if r['run_id'] == payload['run_id'])
        if payload['action'] == 'session_agent_stop':
            row.update(state='stopped', revision=row['revision'] + 1)
        await route.fulfill(json={'ok': True, 'result': deepcopy(row)})

    await page.route('**/api/dream-agents', agents)
    await page.route('**/api/control', control)


async def test_roster_strip_and_single_conversation(chat):
    server, page, prompts, _ = chat
    await page.set_viewport_size({'width': 1700, 'height': 1000})
    rows = [helper('a', 'running', 'monitor this session, i think the agent is spinning its wheels'),
            helper('b', 'running', 'find out why player data is missing'),
            helper('c', 'failed', 'check the build', tool_count=0, events=[], error=(
                'Claude · Anthropic HTTP 404: {"error": {"code": "not_found_error", "message": '
                '"model: claude-sonnet-5.5 was not found. Did you mean claude-sonnet-5-5?"}, "status": 404}'))]
    requests = []
    await fixture(page, rows, requests)
    for row in rows:
        server.bus.publish(Event('session_agent_activity', deepcopy(row)))

    # The conversation keeps one line per helper: no transcript in the middle.
    cards = page.locator('.cw-task')
    await expect(cards).to_have_count(3)
    await expect(cards.nth(0).locator('.cw-task-state')).to_have_text('Working')
    await expect(cards.nth(0)).not_to_have_attribute('open', '')
    await cards.nth(0).locator('summary strong').click()
    await expect(cards.nth(0).locator('.cw-frame')).to_have_count(1)        # only what it is doing now
    await expect(cards.nth(0)).not_to_contain_text('Reply from helper a.')
    await expect(cards.nth(2)).to_contain_text('Claude · Anthropic: model: claude-sonnet-5.5 was not found.')
    await expect(cards.nth(2)).not_to_contain_text('not_found_error')

    # Above the composer: how many are running, and Stop within reach.
    strip = page.locator('#cw-helpers')
    await expect(strip).to_contain_text('2 helpers running')
    await expect(strip.locator('.cw-helper-chip')).to_have_count(2)
    await expect(strip.get_by_role('button', name='Stop all helpers', exact=True)).to_be_visible()

    # The side panel: everyone listed, one conversation shown.
    await strip.locator('.cw-helper-open').nth(1).click()
    roster = page.locator('.ct-roster')
    await expect(roster.locator('.ct-roster-row')).to_have_count(3)
    await expect(roster.locator('.ct-roster-summary')).to_have_text('2 working · 1 finished or stopped')
    await expect(roster.locator('.ct-roster-row[data-selected=true] .ct-roster-sub')).to_have_text(
        'find out why player data is missing')
    shown = page.locator('.ct-runs > .ct-run:visible')
    await expect(shown).to_have_count(1)
    await expect(shown).to_contain_text('Reply from helper b.')
    await expect(shown.get_by_label('Follow-up for this agent')).to_be_visible()
    if SHOTS:
        await page.screenshot(path=os.path.join(SHOTS, 'panel.png'))
    await roster.locator('.ct-roster-pick').filter(has_text='monitor this session').click()
    await expect(page.locator('.ct-runs > .ct-run:visible')).to_contain_text('Reply from helper a.')

    # Stop from the roster stops that helper only; the strip follows.
    await roster.get_by_role('button', name='Stop General purpose', exact=True).first.click()
    await expect(strip).to_contain_text('1 helper running')
    assert [(r['action'], r['run_id'][0]) for r in requests] == [('session_agent_stop', 'b')]
    await strip.locator('.cw-helper-stop').click()
    await expect(strip).to_be_hidden()
    assert [(r['action'], r['run_id'][0]) for r in requests][-1] == ('session_agent_stop', 'a')
    if SHOTS:
        await page.screenshot(path=os.path.join(SHOTS, 'stopped.png'))
    assert not prompts


async def test_no_helpers_opens_on_bringing_one_in(chat):
    _, page, prompts, _ = chat
    await page.set_viewport_size({'width': 1700, 'height': 1000})
    await fixture(page, [], [])
    await page.get_by_role('button', name='Configure Claude agent').click()
    # the four-field launcher (owner, keep Dream minimal): Provider, Model, Reasoning effort, Prompt
    await expect(page.locator('.ct-roster-summary')).to_have_text('No agents yet. Start one above.')
    await expect(page.get_by_label('Prompt for this agent', exact=True)).to_be_focused()
    await expect(page.get_by_role('group', name='Provider', exact=True)).to_be_visible()   # the launcher's own
    await expect(page.get_by_label('Role name', exact=True)).to_be_hidden()      # saved roles stay folded away
    if SHOTS:
        await page.screenshot(path=os.path.join(SHOTS, 'empty.png'))
    assert not prompts


async def test_interrupted_helper_can_be_messaged_in_one_step(chat):
    server, page, prompts, _ = chat
    row = helper('d', 'stopped', 'watch the frames', events=[
        {'id': 'review:t1', 't': 'recovery', 'turn_id': 't1', 'revision': 5, 'text': 'Interrupted work needs review.'}])
    requests = []

    async def control(route):
        payload = route.request.post_data_json
        if not payload.get('action', '').startswith('session_agent_'):
            await route.fallback()
            return
        requests.append(payload)
        if payload['action'] == 'session_agent_answer' and payload['value'] == 'review':
            result = {'run_id': row['run_id'], 'session_id': 'chat-test', 'review': {'turn_id': 't1', 'revision': 5}}
        elif payload['action'] == 'session_agent_answer':
            row.update(events=[], revision=row['revision'] + 1)
            result = deepcopy(row)
        else:
            row.update(state='running', revision=row['revision'] + 1)
            result = deepcopy(row)
        await route.fulfill(json={'ok': True, 'result': result})

    await page.route('**/api/control', control)
    server.bus.publish(Event('session_agent_activity', deepcopy(row)))
    card = page.locator('.cw-task')
    await expect(card).to_contain_text('This helper stopped partway through a step.')
    await card.get_by_label('Follow-up for this agent').fill('carry on, the match is over')
    await card.get_by_role('button', name='Send to agent', exact=True).click()
    await expect(card).to_contain_text('Message sent to this agent.')
    assert [(r['action'], r.get('value')) for r in requests] == [
        ('session_agent_answer', 'review'), ('session_agent_answer', 'dismiss'), ('session_agent_message', None)]
    assert requests[1]['review'] == {'expected_revision': 5, 'acknowledge_unfinished': True,
                                     'owner_note': requests[1]['review']['owner_note']}
    assert requests[2]['prompt'].startswith('[Your last step was interrupted') and requests[2]['prompt'].endswith('the match is over')
    assert not prompts
