"""Actual streamed UI states, without inference or changes to the owner's session."""
from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat as _chat

chat = _chat


async def test_chat_icons_follow_reported_work_and_settle(chat):
    server, page, _, _ = chat
    server.bus.publish(Event('turn_start', {}))
    server.bus.publish(Event('thinking_delta', 'Checking the supplied file.'))
    await expect(page.locator('#cw-phase > .dai')).to_have_attribute('data-icon', 'thinking')
    server.bus.publish(Event('tool_use', {'id': 'icon-read', 'name': 'read_file', 'input': {'path': 'notes.md'}}))
    tool = page.locator('#stream > .tool')
    await expect(tool.locator('summary > .dai')).to_have_attribute('data-icon', 'reading')
    await expect(tool.locator('summary > .dai')).to_have_attribute('data-animated', 'true')
    assert await tool.locator('summary').evaluate("e=>getComputedStyle(e,'::before').display") == 'none'
    await page.set_viewport_size({'width': 390, 'height': 850})
    box = await tool.bounding_box()
    assert box and box['x'] >= 0 and box['x'] + box['width'] <= 390
    server.bus.publish(Event('tool_result', {'id': 'icon-read', 'content': '', 'is_error': False}))
    await expect(tool.locator('summary > .dai')).to_have_attribute('data-icon', 'complete')
    await expect(tool.locator('summary > .dai')).to_have_attribute('data-animated', 'false')
    server.bus.publish(Event('result', {}))
    await expect(page.locator('#cw-phase > .dai')).to_have_attribute('data-icon', 'resting')
    await page.screenshot(path='/tmp/dream402-chat-icons.png')


async def test_shared_tool_mapping_is_conservative_and_mcp_aware(chat):
    _, page, _, _ = chat
    result = await page.evaluate("""() => {
      const s=DreamActivityStates;
      return ['mcp__rea__read_file','run_bash','Task','web_search','apply_patch',
        'upload_file','download_file','pytest','update_plan','memory_recall',
        'unrecognized_capability'].map(s.byTool);
    }""")
    assert result == ['reading', 'terminal', 'delegating', 'searching', 'editing',
                      'upload', 'download', 'testing', 'planning', 'memory', 'tool-call']


async def test_prebuilt_agent_tool_requires_actual_completion_receipt(chat):
    server, page, _, _ = chat
    run = {'session_id': 'chat-test', 'run_id': 'icon-agent', 'name': 'Researcher',
           'provider': 'anthropic', 'state': 'running', 'revision': 1,
           'events': [{'id': 't1', 't': 'tool', 'text': 'Read', 'tool_name': 'read_file',
                       'failed': False, 'status': 'running'}]}
    server.bus.publish(Event('session_agent_activity', run))
    card = page.locator('.cw-task')
    await expect(card.locator('summary > .dai').first).to_have_attribute('data-icon', 'running')
    await expect(card.locator('.cw-task-body .dai')).to_have_attribute('data-icon', 'reading')
    run['revision'] = 2
    run['events'][0]['status'] = 'completed'
    run['events'][0]['result'] = ''
    server.bus.publish(Event('session_agent_activity', run))
    await expect(card.locator('.cw-task-body .dai')).to_have_attribute('data-icon', 'complete')
    run['revision'] = 3
    run['state'] = 'interrupted'
    run['events'][0].pop('status')  # Older saved records have no lifecycle receipt.
    server.bus.publish(Event('session_agent_activity', run))
    await expect(card.locator('.cw-task-body .dai')).to_have_attribute('data-icon', 'interrupted')
    await expect(card.locator('.cw-task-body .dai')).to_have_attribute('data-animated', 'false')


async def test_lucid_icons_keep_worker_labels_and_terminal_status(chat):
    server, page, _, _ = chat
    await page.evaluate("document.documentElement.dataset.dreamView='nested'")
    server.bus.publish(Event('agent_activity', {'run_id': 'icon-worker', 'agent': 'Builder',
                                              'kind': 'status', 'status': 'running'}))
    icon = page.locator('.nd-win[data-run-id="icon-worker"] .nd-state > .dai')
    await expect(icon).to_have_attribute('data-icon', 'running')
    server.bus.publish(Event('agent_activity', {'run_id': 'icon-worker', 'agent': 'Builder',
                                              'kind': 'status', 'status': 'completed'}))
    await expect(icon).to_have_attribute('data-icon', 'complete')
    await expect(icon).to_have_attribute('data-animated', 'false')


async def test_worker_cancelled_tool_and_missing_receipt_have_distinct_icons(chat):
    server, page, _, _ = chat
    def event(kind, **data):
        return Event('agent_activity', {'run_id': 'cancel-icons', 'agent': 'Builder', 'kind': kind, **data})
    server.bus.publish(event('status', status='running'))
    server.bus.publish(event('tool_use', data={'id': 'cancelled', 'name': 'run_bash', 'input': {}}))
    server.bus.publish(event('tool_result', status='interrupted', data={'id': 'cancelled', 'is_error': True, 'content': 'Interrupted'}))
    tool = page.locator('.agent-card .tool').first
    await expect(tool.locator('summary > .dai')).to_have_attribute('data-icon', 'interrupted')
    await expect(tool.locator('.badge')).to_have_text('Interrupted')
    server.bus.publish(event('tool_use', data={'id': 'missing', 'name': 'read_file', 'input': {}}))
    server.bus.publish(event('status', status='completed'))
    missing = page.locator('.agent-card .tool').nth(1)
    await expect(missing.locator('summary > .dai')).to_have_attribute('data-icon', 'warning')
    await expect(missing.locator('.badge')).to_have_text('No result reported')
    server.bus.publish(Event('tool_use', {'id': 'main-cancel', 'name': 'run_bash', 'input': {}}))
    server.bus.publish(Event('tool_result', {'id': 'main-cancel', 'status': 'interrupted', 'is_error': True}))
    main = page.locator('#stream > .tool').last
    await expect(main.locator('summary > .dai')).to_have_attribute('data-icon', 'interrupted')
    await expect(main.locator('.badge')).to_have_text('Interrupted')
