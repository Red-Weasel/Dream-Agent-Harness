"""Bots uses the same icons without guessing completion from its legacy failed flag."""
import json

from playwright.async_api import expect
from test_bots_live import browser as _browser, create, live as _live, setup as _setup

browser = _browser
live = _live
setup = _setup


async def test_bot_tool_icons_follow_explicit_receipts_and_legacy_rows_are_static(live):
    page = live
    await create(page)
    snapshot = page.setup.host.snapshot()
    page.setup.host.snapshot = lambda: snapshot
    bot = snapshot['bots'][0]
    bot['status'] = 'working'
    row = {'id': 'icon-tool', 'v': 1, 't': 'tool', 'text': 'Read',
           'tool_name': 'read_file', 'failed': False, 'status': 'running'}
    bot['messages'].append(row)

    async def push():
        for socket in page.sockets:
            socket.send(json.dumps({'kind': 'snapshot', 'data': snapshot}))

    await push()
    icon = page.locator('.bt-activity > summary > .dai')
    await expect(icon).to_have_attribute('data-icon', 'reading')
    await expect(icon).to_have_attribute('data-animated', 'true')
    row.update(v=2, status='completed', result='')
    await push()
    await expect(icon).to_have_attribute('data-icon', 'complete')
    await expect(icon).to_have_attribute('data-animated', 'false')
    row['v'] = 3
    row.pop('status')
    await push()
    await expect(icon).to_have_attribute('data-icon', 'warning')
    await expect(icon).to_have_attribute('data-animated', 'false')
    row.update(v=4, status='running')
    bot['status'] = 'idle'
    await push()
    await expect(icon).to_have_attribute('data-icon', 'warning')
    await expect(icon).to_have_attribute('data-animated', 'false')
