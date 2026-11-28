"""Actual Chat activity rendering and lifecycle, using scripted events only."""
import pytest
from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat  # noqa: F401


async def prepare(page, width=1440):
    await page.set_viewport_size({'width': width, 'height': 960 if width > 600 else 844})
    await expect(page.locator('link[href="/assets/chat-activity.css"]')).to_have_count(1)
    await expect(page.locator('#stream')).to_have_attribute('data-feed-detail', 'compact')


@pytest.mark.parametrize('width', [1440, 390])
async def test_live_thinking_tool_completion_and_keyboard_inspection(chat, width, tmp_path):
    srv, page, prompts, _ = chat
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    await prepare(page, width)
    prompt = 'Check the project notes and report what changed.'
    path = 'docs/project/notes.md'
    result = 'Notes checked. Two references need updating.'

    def publish(kind, data):
        srv.bus.publish(Event(kind, data))

    async def assert_icon(row, name, active):
        glyph = row.locator(':scope > summary > [data-dream-activity-icon]')
        await expect(glyph).to_have_attribute('data-icon', name)
        await expect(glyph).to_have_attribute('data-animated', str(active).lower())
        await expect(glyph).to_have_css('animation-name', 'dream-activity-alive' if active else 'none')

    await srv._accept_prompt(prompt)
    publish('thinking_delta', 'I will compare the current notes with the requested changes.')
    thought = page.locator('#stream .think')
    summary = thought.locator('summary')
    await expect(thought).to_have_attribute('data-active', 'true')
    await expect(summary.locator('.think-tail')).to_contain_text('requested changes')
    await assert_icon(thought, 'thinking', True)
    await summary.focus()
    await page.keyboard.press('Enter')
    await expect(thought).to_have_attribute('open', '')
    await expect(thought.locator(':scope > div')).to_be_visible()
    await page.keyboard.press('Enter')
    await expect(thought).not_to_have_attribute('open', '')
    await page.screenshot(path=str(tmp_path / f'dream333-activity-thinking-{width}.png'), animations='disabled')

    publish('tool_preview', '<tool_call><function=read_file><parameter=path>' + path)
    preview = page.get_by_label('Tool call being written')
    await expect(preview).to_contain_text(path)
    await expect(thought).to_have_attribute('data-active', 'false')
    await assert_icon(thought, 'thinking', False)
    publish('tool_use', {'id': 'notes', 'name': 'read_file', 'input': {'path': path}})
    tool = page.locator('#stream .tool')
    await expect(preview).to_have_count(0)
    await expect(tool).to_have_attribute('data-active', 'true')
    await expect(tool.locator('.badge')).to_have_text('Running')
    await assert_icon(tool, 'reading', True)
    await expect(tool.locator('.targ')).to_be_visible()
    await page.screenshot(path=str(tmp_path / f'dream333-activity-running-{width}.png'), animations='disabled')

    publish('tool_result', {'id': 'notes', 'content': result, 'is_error': False})
    await expect(tool).to_have_attribute('data-active', 'false')
    await expect(tool.locator('.badge')).to_have_text('Completed')
    await assert_icon(tool, 'complete', False)
    await tool.locator('summary').focus()
    await page.keyboard.press('Space')
    await expect(tool.locator('.feed-preview')).to_have_text(result)
    inspect = tool.get_by_role('button', name='Inspect arguments', exact=False)
    await inspect.focus()
    await page.keyboard.press('Enter')
    await expect(inspect).to_have_attribute('aria-expanded', 'true')
    await expect(tool.locator('.feed-full').first).to_be_visible()
    await expect(tool.locator('.feed-full').first).to_contain_text(path)
    publish('text_delta', 'The notes are checked. Two references need updating.')
    publish('result', {})
    await expect(page.locator('#stat')).to_have_text('Ready')
    await page.screenshot(path=str(tmp_path / f'dream333-activity-completed-{width}.png'), animations='disabled')
    await expect(tool).to_have_css('background-color', 'rgb(4, 4, 4)')
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert await tool.evaluate('el => el.scrollWidth <= el.clientWidth + 1')
    assert not errors
    assert prompts == [prompt]


async def test_reduced_motion_errors_interruption_and_replay(chat, tmp_path):
    srv, page, _, _ = chat
    await prepare(page)
    await page.emulate_media(reduced_motion='reduce')
    srv.bus.publish(Event('thinking_delta', 'Check the source before making a claim.'))
    thought = page.locator('#stream .think')
    await expect(thought).to_have_attribute('data-active', 'true')
    glyph = thought.locator(':scope > summary > [data-dream-activity-icon]')
    await expect(glyph).to_be_visible()
    await expect(glyph).to_have_css('animation-name', 'none')
    assert await glyph.locator('.dai-part').evaluate_all(
        "parts => parts.length > 0 && parts.every(p => getComputedStyle(p).animationName === 'none')"
    )
    srv.bus.publish(Event('text_delta', 'Reading the source now.'))
    await expect(thought).to_have_attribute('data-active', 'false')
    srv.bus.publish(Event('tool_use', {'id': 'bad', 'name': 'read_file', 'input': {'path': 'missing.md'}}))
    srv.bus.publish(Event('tool_result', {'id': 'bad', 'content': 'File not found: missing.md', 'is_error': True}))
    failed = page.locator('#stream .tool.err')
    await expect(failed).to_have_attribute('data-active', 'false')
    await expect(failed.locator('.badge')).to_have_text('Failed')
    await expect(failed.locator('.feed-preview')).to_be_visible()
    srv.bus.publish(Event('tool_use', {'id': 'stop', 'name': 'grep', 'input': {'pattern': 'source'}}))
    srv.bus.publish(Event('turn_end', {'interrupted': True}))
    stopped = page.locator('#stream .tool.incomplete')
    await expect(stopped).to_have_attribute('data-active', 'false')
    await expect(stopped.locator('.badge')).to_have_text('Interrupted')
    await page.reload()
    await prepare(page)
    await expect(page.locator('#stream .tool')).to_have_count(2)
    await expect(page.locator('#stream [data-active=true]')).to_have_count(0)
    await expect(page.locator('#stream .tool.err .feed-preview')).to_be_visible()
    await page.screenshot(path=str(tmp_path / 'dream333-activity-errors-reduced-motion.png'), animations='disabled')


@pytest.mark.parametrize('terminal', ['error', 'result'])
async def test_terminal_event_clears_unfinished_activity_without_claiming_success(chat, terminal):
    srv, page, _, _ = chat
    await prepare(page)
    srv.bus.publish(Event('tool_use', {'id': 'pending', 'name': 'read_file', 'input': {'path': 'notes.md'}}))
    srv.bus.publish(Event('thinking_delta', 'Reviewing the partial result.'))
    await expect(page.locator('#stream [data-active=true]')).to_have_count(2)
    srv.bus.publish(Event(terminal, 'Connection lost' if terminal == 'error' else {}))
    await expect(page.locator('#stream [data-active=true]')).to_have_count(0)
    await expect(page.locator('#stream .tool .badge')).to_have_text('No result reported')


async def test_worker_report_and_terminal_status_do_not_leave_a_live_spark(chat):
    srv, page, _, _ = chat
    await prepare(page)
    def activity(kind, **data):
        srv.bus.publish(Event('agent_activity', {'run_id': 'worker-fixture', 'agent': 'Reviewer', 'kind': kind, **data}))
    activity('thinking_report', text='The response included this reasoning.')
    await expect(page.locator('.agent-card .think')).to_have_attribute('data-active', 'false')
    activity('request', request=2)
    activity('thinking_delta', text='Checking another file.')
    await expect(page.locator('.agent-card .think').last).to_have_attribute('data-active', 'true')
    activity('tool_use', tool={'id': 'worker-tool', 'name': 'read_file', 'input': {'path': 'notes.md'}})
    await expect(page.locator('.agent-card .think').last).to_have_attribute('data-active', 'false')
    await expect(page.locator('.agent-card .tool')).to_have_attribute('data-active', 'true')
    activity('status', status='interrupted')
    await expect(page.locator('.agent-card [data-active=true]')).to_have_count(0)
    await expect(page.locator('.agent-card .tool .badge')).to_have_text('Interrupted')


@pytest.mark.parametrize('transition', ['text_delta', 'tool_use', 'request', 'thinking_report'])
async def test_worker_display_cap_still_finishes_thinking(chat, transition):
    srv, page, _, _ = chat
    await prepare(page)
    def activity(kind, **data):
        srv.bus.publish(Event('agent_activity', {'run_id': 'capped-worker', 'agent': 'Reviewer', 'kind': kind, **data}))
    for index in range(99):
        activity('request', request=index + 1)
    activity('thinking_delta', text='This is the last visible activity item.')
    thought = page.locator('.agent-card .think')
    await expect(thought).to_have_attribute('data-active', 'true')
    activity(transition, text='Reasoning finished.', request=100,
             tool={'id': 'over-cap', 'name': 'read_file', 'input': {'path': 'notes.md'}})
    await expect(thought).to_have_attribute('data-active', 'false')
    await expect(page.locator('.agent-item-limit')).to_contain_text('omitted after 100 items')
    await expect(page.locator('.agent-card .agent-request')).to_have_count(99)
    await expect(page.locator('.agent-card .think')).to_have_count(1)
    await expect(page.locator('.agent-card .tool,.agent-card .agent-answer')).to_have_count(0)
