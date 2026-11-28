"""A discarded generation preview must not imply a tool ran or erase prior receipts."""
import re

from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat as _chat

chat = _chat


async def test_preview_reset_keeps_completed_tool_receipts(chat):
    server, page, prompts, _ = chat
    server.bus.publish(Event('turn_start', {}))
    server.bus.publish(Event('tool_use', {'id': 'completed', 'name': 'run_bash', 'input': {'command': 'fixture'}}))
    server.bus.publish(Event('tool_result', {'id': 'completed', 'content': 'exit 0; saved', 'is_error': False}))
    server.bus.publish(Event('tool_preview', '<tool_call>unfinished invalid JSON'))
    await expect(page.locator('.tool-preview')).to_contain_text('unfinished invalid JSON')
    server.bus.publish(Event('tool_preview', ''))
    await expect(page.locator('.tool-preview')).to_have_count(0)
    await expect(page.locator('#stream > .tool')).to_have_count(1)
    await expect(page.locator('#stream > .tool .badge')).to_have_text('Completed')
    assert prompts == []


async def test_rejected_artifact_preview_is_discarded_before_corrected_path(chat):
    server, page, prompts, _ = chat
    server.bus.publish(Event('turn_start', {}))
    server.bus.publish(Event('tool_preview', '<tool_call>{"name":"write_file","arguments":{"path":"rejected.html","content":"'))
    server.bus.publish(Event('tool_preview', 'REJECTED CONTENT'))
    await expect(page.locator('#artname')).to_have_text('rejected.html')
    await expect(page.locator('#artbody pre')).to_contain_text('REJECTED CONTENT')
    server.bus.publish(Event('tool_preview', ''))
    await expect(page.locator('body')).not_to_have_class(re.compile(r'.*\bchat-art\b.*'))
    server.bus.publish(Event('tool_preview', '<tool_call>{"name":"write_file","arguments":{"path":"corrected.html","content":"'))
    server.bus.publish(Event('tool_preview', 'CORRECTED CONTENT'))
    await expect(page.locator('#artname')).to_have_text('corrected.html')
    await expect(page.locator('#artbody pre')).to_contain_text('CORRECTED CONTENT')
    await expect(page.locator('#artbody pre')).not_to_contain_text('REJECTED CONTENT')
    assert prompts == []
