"""DREAM-441: a busy helper can be messaged and stopped from a bar that stays at the bottom of its details."""
from copy import deepcopy

from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat as _chat

chat = _chat


def busy_run():
    return {'session_id': 'chat-test', 'run_id': 'e' * 32, 'provider': 'anthropic', 'name': 'Helper',
            'model': 'claude-fixture', 'state': 'running', 'revision': 1, 'prompt': 'Watch the frames',
            'result': '', 'error': '', 'tool_count': 3,
            'events': [{'id': f'e{i}', 't': 'tool', 'text': 'Ran a command', 'input': 'x' * 400,
                        'result': 'line\n' * 40} for i in range(12)]}


async def test_message_sent_while_busy_stops_the_step_then_delivers_it(chat):
    server, page, prompts, _ = chat
    row, requests = busy_run(), []

    async def control(route):
        payload = route.request.post_data_json
        if not payload['action'].startswith('session_agent_'):
            await route.fallback()
            return
        requests.append(payload)
        if payload['action'] == 'session_agent_stop':
            row.update(state='stopped', revision=row['revision'] + 1, events=[
                {'id': 'review:t1', 't': 'recovery', 'turn_id': 't1', 'revision': 7,
                 'text': 'Interrupted work needs review.'}])
            result = deepcopy(row)
        elif payload['action'] == 'session_agent_answer' and payload['value'] == 'review':
            result = {'run_id': row['run_id'], 'session_id': 'chat-test', 'review': {'turn_id': 't1', 'revision': 7}}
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
    await card.locator('summary').first.click()
    box = card.get_by_label('Follow-up for this agent')
    await expect(box).to_be_visible()
    await expect(card.get_by_role('button', name='Stop agent', exact=True)).to_be_visible()
    await expect(card.get_by_role('button', name='Send now', exact=True)).to_be_visible()
    # With output taller than the screen scrolled to its start, the bar is still on screen.
    await card.evaluate("n => n.querySelectorAll('.ct-run details').forEach(d => { d.open = true; })")
    height = await page.evaluate('innerHeight')
    assert (await card.bounding_box())['height'] > height
    await card.locator('summary').first.scroll_into_view_if_needed()
    bar = await card.locator('.cw-agent-bar').bounding_box()
    assert bar and 0 <= bar['y'] and bar['y'] + bar['height'] <= height + 1
    await box.fill("I'm rebooting the target; wait for it.")
    await card.get_by_role('button', name='Send now', exact=True).click()
    await expect(card).to_contain_text('Message sent to this agent.')
    actions = [(p['action'], p.get('value')) for p in requests]
    assert actions == [('session_agent_stop', None), ('session_agent_answer', 'review'),
                       ('session_agent_answer', 'dismiss'), ('session_agent_message', None)]
    assert requests[2]['review']['acknowledge_unfinished'] is True and requests[2]['review']['expected_revision'] == 7
    message = requests[3]['prompt']
    assert message.startswith('[The owner stopped your last step') and message.endswith("wait for it.")
    assert len(requests[3]['message_id']) == 32
    assert not prompts
