"""Compact activity is turn/speaker bound; attention and replies remain actionable."""
import json

import pytest
from playwright.async_api import expect
from test_bots_live import browser as _browser, create, live as _live, setup as _setup

browser = _browser
live = _live
setup = _setup


def tool(identity, *, who=None, turn='turn-a', status='completed'):
    return dict(id=identity, v=1, t='tool', who=who, turn_id=turn,
                tool_name='read_file', text='Read a file', arg=identity + '.md',
                input='fixture input', result='fixture receipt' if status == 'completed' else '',
                failed=status == 'failed', status=status)


async def fixture(page):
    await create(page)
    await page.evaluate("DreamBots.act('panel-close')")
    snapshot = page.setup.host.snapshot()
    page.setup.host.snapshot = lambda: snapshot
    bot = snapshot['bots'][0]
    bot['status'] = 'working'
    bot['messages'] = []

    async def push():
        for socket in page.sockets:
            socket.send(json.dumps({'kind': 'snapshot', 'data': snapshot}))

    return snapshot, bot, push


async def test_long_activity_is_one_line_expandable_and_stable_during_updates(live):
    page = live
    _, bot, push = await fixture(page)
    bot['messages'] = [tool('step-' + str(i)) for i in range(30)]
    bot['messages'][-1]['status'] = 'running'
    await push()
    group = page.locator('.bt-stream > .bt-activity')
    await expect(group).to_have_count(1)
    await expect(group.locator(':scope > summary')).to_contain_text('Running · read file')
    await expect(group.locator(':scope > summary')).to_contain_text('30 entries')
    await expect(group.locator('.bt-tool')).to_have_count(0)
    await group.locator(':scope > summary').focus()
    await page.keyboard.press('Enter')
    await expect(group).to_have_attribute('open', '')
    await expect(group.locator('.bt-tool')).to_have_count(30)
    await group.locator('.bt-tool summary').last.click()
    await expect(group.locator('.bt-tool-body').last).to_contain_text('fixture input')
    await group.locator(':scope > summary').focus()
    bot['messages'].append(tool('step-30'))
    await push()
    await expect(group.locator(':scope > summary')).to_contain_text('31 entries')
    await expect(group).to_have_attribute('open', '')
    await expect(group.locator(':scope > summary')).to_be_focused()
    await expect(group.locator('.bt-tool').nth(29)).to_have_attribute('open', '')
    await page.keyboard.press('Enter')
    await expect(group).not_to_have_attribute('open', '')
    for width in (1440, 390):
        await page.set_viewport_size({'width': width, 'height': 900})
        await page.screenshot(path=f'/tmp/dream407-bots-activity-{width}.png')
        assert await page.locator('.bt-stream').evaluate('n => n.scrollWidth <= n.clientWidth + 1')


async def test_attention_answers_and_unknown_receipts_never_disappear(live):
    page = live
    snapshot, bot, push = await fixture(page)
    unknown = tool('legacy')
    unknown.pop('status')
    bot['messages'] = [unknown,
        dict(id='approval', t='approval', v=1, state='pending', tool='Run a command', command='pwd', actions=['allow','deny']),
        tool('failed', status='failed'),
        dict(id='question', t='choice', v=1, q='Which folder?', options=['Source','Docs']),
        dict(id='reply', t='msg', v=1, who='bot', text='I need your answer.'),
        dict(id='recovery', t='recovery', v=1, text='Interrupted work needs review.'),
        dict(id='stopped', t='failed', v=1, text='Provider failed.')]
    await push()
    await expect(page.locator('.bt-activity > summary')).to_contain_text('Reported')
    await expect(page.locator('.bt-activity > summary > .dai')).to_have_attribute('data-animated', 'false')
    snapshot['preferences']['show_tool_activity'] = False
    await push()
    await expect(page.locator('.bt-activity')).to_have_count(0)
    await expect(page.get_by_role('button', name='Allow once', exact=True)).to_be_visible()
    await expect(page.locator('.bt-stream > .bt-tool')).to_be_visible()
    await expect(page.get_by_role('button', name='Source', exact=True)).to_be_visible()
    await expect(page.get_by_text('I need your answer.', exact=True)).to_be_visible()
    await expect(page.get_by_role('button', name='Review interrupted work')).to_be_visible()
    await expect(page.get_by_text('Provider failed.', exact=True)).to_be_visible()


async def test_groups_keep_each_participant_and_turn_separate(live):
    page = live
    snapshot, bot, push = await fixture(page)
    other = dict(bot, id='second', name='Reviewer', messages=[])
    snapshot['bots'].append(other)
    snapshot['groups'] = [dict(id='team', name='Team', members=[bot['id'],other['id']], status='working',
        messages=[tool('a', who=bot['id']), tool('b', who=other['id']), tool('c', who=bot['id']),
                  tool('d', who=bot['id'], turn='turn-b')])]
    await push()
    await page.evaluate("DreamBots.act('select',{kind:'group',id:'team'})")
    groups = page.locator('.bt-stream > .bt-activity')
    await expect(groups).to_have_count(3)
    await expect(groups.nth(0).locator('summary')).to_contain_text('Scout: Completed')
    await expect(groups.nth(0).locator('summary')).to_contain_text('2 entries')
    await expect(groups.nth(1).locator('summary')).to_contain_text('Reviewer: Completed')
    await expect(groups.nth(2).locator('summary')).to_contain_text('1 entry')


async def test_resolved_permissions_are_inspectable_but_denial_stays_visible(live):
    page = live
    _, bot, push = await fixture(page)
    bot['messages'] = [dict(id='allowed',t='approval',v=1,turn_id='turn-a',state='Allowed once',tool='Read folder',command='/fixture'),
                       tool('read'),dict(id='denied',t='approval',v=1,state='Denied',tool='Run a command',command='false')]
    await push()
    group = page.locator('.bt-activity')
    await expect(group.locator(':scope > summary')).to_contain_text('2 entries')
    await expect(page.get_by_text('Denied', exact=True)).to_be_visible()
    await expect(page.get_by_text('Allowed once', exact=True)).to_have_count(0)
    await group.locator(':scope > summary').click()
    await expect(page.get_by_text('Allowed once', exact=True)).to_be_visible()


@pytest.mark.parametrize('failure_marker', ['missing', None])
async def test_unclassified_legacy_tool_stays_visible_with_activity_on_or_off(live, failure_marker):
    page = live
    snapshot, bot, push = await fixture(page)
    legacy = tool('legacy-unknown')
    legacy.pop('status')
    legacy['text'] = 'Legacy outcome unavailable'
    if failure_marker == 'missing':
        legacy.pop('failed')
    else:
        legacy['failed'] = failure_marker
    ordinary = tool('ordinary')
    bot['messages'] = [ordinary, legacy]
    await push()
    await expect(page.locator('.bt-activity')).to_have_count(1)
    await expect(page.locator('.bt-stream > .bt-tool')).to_contain_text('Legacy outcome unavailable')
    snapshot['preferences']['show_tool_activity'] = False
    await push()
    await expect(page.locator('.bt-activity')).to_have_count(0)
    await expect(page.locator('.bt-stream > .bt-tool')).to_have_count(1)
    await expect(page.locator('.bt-stream > .bt-tool')).to_contain_text('Legacy outcome unavailable')


@pytest.mark.parametrize('outcome', ['unknown', 'outcome_unknown', 'cancelled', 'future-status', None])
async def test_explicit_uncertain_outcome_is_visible_even_when_failed_false(live, outcome):
    page = live
    snapshot, bot, push = await fixture(page)
    uncertain = tool('uncertain', status=outcome)
    uncertain['text'] = 'Exact uncertain receipt'
    assert uncertain['failed'] is False
    bot['messages'] = [tool('ordinary'), uncertain]
    await push()
    await expect(page.locator('.bt-activity')).to_have_count(1)
    standalone = page.locator('.bt-stream > .bt-tool')
    await expect(standalone).to_have_count(1)
    await expect(standalone).to_contain_text('Exact uncertain receipt')
    snapshot['preferences']['show_tool_activity'] = False
    await push()
    await expect(page.locator('.bt-activity')).to_have_count(0)
    await expect(standalone).to_have_count(1)
    await expect(standalone).to_contain_text('Exact uncertain receipt')
