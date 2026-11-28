"""Recovery review through real isolated host/transport and CPU-only Chromium."""
# Imported pytest fixtures are injected by argument name.
# ruff: noqa: F811
import asyncio

from playwright.async_api import expect

from test_bots_host import eventually, setup  # noqa: F401
from test_bots_live import live  # noqa: F401
from test_bots_look import browser  # noqa: F401


async def interrupted(page, *, legacy=False):
    host = page.setup.host
    bot = page.setup.store.create('Recovery Scout', '', 'claude')
    if legacy:
        row = host._log_new(bot.id, {'t': 'msg', 'who': 'you', 'text': 'Original task',
                                     'conversation': 'dm:' + bot.id, 'delivery': 'uncertain', 'delivered': True})
        turn, aid = row['id'], None
    else:
        turn = await host.send(bot.id, 'Original task')
        await eventually(lambda: page.setup.fleet and page.setup.fleet[-1].prompts)
        receipt = host.procs[bot.id].instance._bot_action_receipt
        aid = receipt('intent', tool='fixture_write', arguments_sha256='a' * 64)
        good = receipt('intent', tool='fixture_read', arguments_sha256='b' * 64)
        receipt('returned-success', action_id=good)
        host.on_event(bot.id, 'text_delta', 'Partial progress is unverified')
        await host.stop_turn(bot.id)
    page.push()
    await page.evaluate("id => DreamBots.act('select', {kind:'bot', id})", bot.id)
    await page.get_by_role('button', name='Review interrupted work', exact=True).click()
    dialog = page.get_by_role('dialog', name='Review interrupted work', exact=True)
    await expect(dialog.get_by_text('Original task', exact=True)).to_be_visible()
    return bot, turn, aid, dialog


async def test_review_resume_reports_failure_draft_and_single_continuation(live):
    page = live
    bot, turn, aid, dialog = await interrupted(page)
    await expect(dialog.get_by_text('Returned successfully (effect not independently verified)', exact=True)).to_be_visible()
    assert len(page.setup.fleet) == 1

    resume = dialog.get_by_role('button', name='Resume remaining work', exact=True)
    await expect(resume).to_be_disabled()
    await dialog.get_by_role('textbox', name='Review report for fixture_write').fill('The write happened. Do not repeat it.')
    note = dialog.get_by_role('textbox', name='What should happen next?')
    await note.fill('Continue the remaining task after inspecting the file.')
    page.fail_action = 'recovery-resume'
    await resume.click()
    await expect(dialog.get_by_role('alert')).to_contain_text('kept')
    await expect(note).to_have_value('Continue the remaining task after inspecting the file.')
    page.push()
    await expect(note).to_have_value('Continue the remaining task after inspecting the file.')
    await note.press('Escape')
    await expect(dialog).to_have_count(0)
    opener = page.get_by_role('button', name='Review interrupted work', exact=True)
    await expect(opener).to_be_focused()
    await opener.press('Enter')
    await expect(note).to_have_value('Continue the remaining task after inspecting the file.')
    page.fail_action = None
    await resume.evaluate('n => {n.click(); n.click();}')
    await eventually(lambda: len(page.setup.fleet) == 2 and page.setup.fleet[-1].prompts)
    await expect(dialog).to_have_count(0)
    assert len(page.setup.fleet[-1].prompts) == 1
    assert 'Do not repeat it.' in page.setup.fleet[-1].prompts[0]
    sent = [a for a in page.actions if a['type'] == 'recovery-resume']
    assert len(sent) == 2  # One refused attempt and one explicit successful attempt.
    assert sent[-1]['p']['reconciled_actions'] == {aid: 'The write happened. Do not repeat it.'}
    assert sent[-1]['sel'] == {'kind': 'bot', 'id': bot.id}
    assert sent[-1]['p']['id'] == turn


async def test_group_review_resumes_only_explicit_member(live):
    page = live
    host = page.setup.host
    first, second = [page.setup.store.create(n, '', 'claude') for n in ('First', 'Second')]
    gid = host.create_group('Recovery team', [first.id, second.id])
    sent = await host.send_group(gid, 'Original group request')
    await eventually(lambda: len(page.setup.fleet) == 2 and all(e.prompts for e in page.setup.fleet))
    aid = host.procs[first.id].instance._bot_action_receipt('intent', tool='fixture_write', arguments_sha256='c' * 64)
    await host.stop_turn(first.id)
    page.setup.fleet[1].finish()
    await eventually(lambda: not host.procs[second.id].turn_active)
    page.push()
    await page.evaluate("id => DreamBots.act('select',{kind:'group',id})", gid)
    await page.get_by_role('button', name='Review interrupted work', exact=True).click()
    dialog = page.get_by_role('dialog', name='Review interrupted work', exact=True)
    await expect(dialog.get_by_text('Only this group member will continue;', exact=False)).to_be_visible()
    await expect(dialog.get_by_text('Bot: First', exact=True)).to_be_visible()
    await expect(dialog.get_by_role('heading', name='Saved progress and failure history')).to_be_visible()
    await expect(dialog.get_by_text('This records the interrupted turn, not the current connection status.', exact=False)).to_be_visible()
    await expect(dialog.get_by_text('If ChatGPT access expired,', exact=False)).to_have_count(0)
    await expect(dialog.get_by_text('Updating a connection does not resume work.', exact=False)).to_be_visible()
    await dialog.get_by_role('textbox', name='Review report for fixture_write').fill('Inspected member output; write occurred.')
    await dialog.get_by_role('textbox', name='What should happen next?').fill('Continue this member only.')
    await dialog.get_by_role('button', name='Resume remaining work', exact=True).click()
    await expect(dialog).to_have_count(0)
    await eventually(lambda: len(page.setup.fleet) == 3 and page.setup.fleet[-1].prompts)
    assert 'Continue this member only.' in page.setup.fleet[-1].prompts[0]
    assert len(page.setup.fleet[1].prompts) == 1
    payload = next(a for a in page.actions if a['type'] == 'recovery-resume')
    assert payload['sel'] == {'kind': 'group', 'id': gid}
    assert payload['p']['bot_id'] == first.id
    assert payload['p']['reconciled_actions'] == {aid: 'Inspected member output; write occurred.'}
    assert payload['p']['id'] == sent['messages'][0]


async def test_late_review_does_not_follow_changed_selection(live):
    page = live
    _, _, _, dialog = await interrupted(page, legacy=True)
    await dialog.get_by_role('button', name='Close', exact=True).click()
    another = page.setup.store.create('Other bot', '', 'claude')
    page.push()
    entered, release = asyncio.Event(), asyncio.Event()
    async def held(route):
        if route.request.post_data_json['type'] != 'recovery-review':
            await route.fallback()
            return
        entered.set()
        await release.wait()
        await route.fallback()
    await page.route('**/api/act', held)
    await page.get_by_role('button', name='Review interrupted work', exact=True).click()
    await asyncio.wait_for(entered.wait(), 3)
    await page.evaluate("id => DreamBots.act('select',{kind:'bot',id})", another.id)
    release.set()
    await expect(dialog).to_have_count(0)
    await expect(page.get_by_role('textbox', name='Message Other bot')).to_be_visible()
    assert not any(a['type'] == 'recovery-resume' for a in page.actions)
    assert page.setup.fleet == []


async def test_legacy_blank_note_can_leave_unfinished_and_explicitly_send_new_work(live):
    page = live
    host = page.setup.host
    bot, turn, _, dialog = await interrupted(page, legacy=True)
    await dialog.get_by_role('button', name='Close', exact=True).click()
    text = page.get_by_role('textbox', name='Message Recovery Scout')
    await text.fill('A separate new task')
    await page.get_by_role('button', name='Review interrupted work', exact=True).click()
    error = host._log_new(bot.id, {'t': 'failed', 'text': 'Claude HTTP 400: invalid tool schema'})
    queued = host._log_new(bot.id, {'t': 'msg', 'who': 'you', 'text': 'Held task',
                                    'conversation': 'dm:' + bot.id, 'queued': True, 'delivered': False})
    host._held.setdefault(bot.id, []).append(host._queued_entry(queued))
    page.push()
    note = dialog.get_by_role('textbox', name='What should happen next?')
    leave = dialog.get_by_role('button', name='Leave unfinished', exact=True)
    resume = dialog.get_by_role('button', name='Resume remaining work', exact=True)
    await expect(leave).to_be_disabled()
    await dialog.get_by_role('checkbox', name='I reviewed possible effects of this older turn.').check()
    await expect(leave).to_be_disabled()
    await dialog.get_by_role('checkbox', name='I reviewed possible effects and want to leave this task unfinished.').check()
    await expect(note).to_have_value('')
    await expect(leave).to_be_enabled()
    await expect(resume).to_be_disabled()
    for width, height in [(1440, 900), (390, 844)]:
        await page.set_viewport_size({'width': width, 'height': height})
        assert await dialog.evaluate('n=>n.scrollWidth<=n.clientWidth+1')
        await page.screenshot(path=f'/tmp/dream387-unfinished-{width}.png')
    await leave.focus()
    await page.keyboard.press('Enter')
    await expect(dialog).to_have_count(0)
    await expect(page.get_by_role('button', name='Review interrupted work', exact=True)).to_have_count(0)
    await expect(page.get_by_text('Needs attention: interrupted work', exact=True)).to_have_count(0)
    await expect(page.get_by_text('Claude HTTP 400: invalid tool schema', exact=True)).to_be_visible()
    assert not any(r['t'] == 'recovery' for r in host.messages(bot.id))
    assert host._log[bot.id][error['id']]['text'] == 'Claude HTTP 400: invalid tool schema'
    assert host._log[bot.id][turn]['recovery']['owner_note'] == 'Reviewed possible effects and left this task unfinished.'
    assert host._log[bot.id][queued['id']]['queued'] is True
    assert page.setup.fleet == []
    await page.set_viewport_size({'width': 1440, 'height': 900})
    await expect(text).to_have_value('A separate new task')
    await text.press('Enter')
    await eventually(lambda: page.setup.fleet and page.setup.fleet[-1].prompts)
    assert page.setup.fleet[-1].prompts == ['A separate new task']
    assert host._log[bot.id][queued['id']]['queued'] is True


async def test_blank_unfinished_note_survives_stale_review_and_failed_retry(live):
    page = live
    bot, turn, _, dialog = await interrupted(page, legacy=True)
    leave = dialog.get_by_role('button', name='Leave unfinished', exact=True)
    await dialog.get_by_role('checkbox', name='I reviewed possible effects and want to leave this task unfinished.').check()
    await expect(leave).to_be_enabled()  # Older-turn acknowledgment is only needed to resume.
    row = page.setup.host._log[bot.id][turn]
    row['recovery_note'] = 'Updated review evidence'
    page.setup.host._log_update(bot.id, row)
    page.push()
    await expect(leave).to_be_disabled()
    await expect(dialog.get_by_role('alert')).to_contain_text('changed')
    await dialog.get_by_role('button', name='Reload review', exact=True).click()
    await expect(leave).to_be_enabled()
    page.fail_action = 'recovery-dismiss'
    await leave.click()
    await expect(dialog.get_by_role('alert')).to_contain_text('draft is kept')
    await expect(dialog.get_by_role('textbox', name='What should happen next?')).to_have_value('')
    page.fail_action = None
    await leave.click()
    await expect(dialog).to_have_count(0)
    requests = [a for a in page.actions if a['type'] == 'recovery-dismiss']
    assert len(requests) == 2
    assert requests[0]['p'] == requests[1]['p']
    assert requests[0]['p']['owner_note'] == 'Reviewed possible effects and left this task unfinished.'
    assert page.setup.fleet == []


async def test_blank_unfinished_note_lost_acknowledgment_keeps_saved_review_idempotent(live):
    page = live
    bot, turn, _, dialog = await interrupted(page, legacy=True)
    await dialog.get_by_role('checkbox', name='I reviewed possible effects and want to leave this task unfinished.').check()
    page.action_failures['recovery-dismiss'] = ['delivered-nonjson']
    leave = dialog.get_by_role('button', name='Leave unfinished', exact=True)
    await expect(leave).to_be_enabled()
    await leave.click()
    await expect(dialog.get_by_role('alert')).to_contain_text('changed')
    await expect(leave).to_be_disabled()
    sent = next(a for a in page.actions if a['type'] == 'recovery-dismiss')
    saved = dict(page.setup.host._log[bot.id][turn]['recovery'])
    replay = await page.setup.host.act(sent)
    assert replay == {'id': turn, 'dismissed': True, 'duplicate': True}
    assert page.setup.host._log[bot.id][turn]['recovery'] == saved
    await dialog.get_by_role('button', name='Close', exact=True).click()
    await expect(page.get_by_role('button', name='Review interrupted work', exact=True)).to_have_count(0)
    assert page.setup.fleet == []


async def test_legacy_acknowledgment_keyboard_and_responsive_review(live):
    page = live
    _, _, _, dialog = await interrupted(page, legacy=True)
    await dialog.get_by_role('textbox', name='What should happen next?').fill('Inspected prior effects; continue remaining work.')
    resume = dialog.get_by_role('button', name='Resume remaining work', exact=True)
    await expect(resume).to_be_disabled()
    await dialog.get_by_role('checkbox', name='I reviewed possible effects of this older turn.').check()
    await expect(resume).to_be_enabled()
    for width, height in [(1440, 900), (390, 844)]:
        await page.set_viewport_size({'width': width, 'height': height})
        assert await dialog.evaluate('n=>n.scrollWidth<=n.clientWidth+1')
        await page.screenshot(path=f'/tmp/dream382-recovery-{width}.png')
    await resume.focus()
    await page.keyboard.press('Tab')
    assert await dialog.evaluate('n=>n.contains(document.activeElement)')
    await page.keyboard.press('Escape')
    await expect(dialog).to_have_count(0)
    assert page.setup.fleet == []


async def test_new_revision_requires_reload_and_keeps_report(live):
    page = live
    bot, turn, _, dialog = await interrupted(page)
    note = dialog.get_by_role('textbox', name='What should happen next?')
    await note.fill('Keep this review draft')
    await dialog.get_by_role('textbox', name='Review report for fixture_write').fill('Inspected file')
    await dialog.get_by_role('checkbox', name='I reviewed possible effects and want to leave this task unfinished.').check()
    row = page.setup.host._log[bot.id][turn]
    row['recovery_note'] = 'Another owner reviewed this turn'
    page.setup.host._log_update(bot.id, row)
    page.push()
    await expect(dialog.get_by_role('alert')).to_contain_text('changed')
    await expect(dialog.get_by_role('button', name='Resume remaining work', exact=True)).to_be_disabled()
    await expect(dialog.get_by_role('button', name='Leave unfinished', exact=True)).to_be_disabled()
    await dialog.get_by_role('button', name='Reload review', exact=True).click()
    await expect(note).to_have_value('Keep this review draft')
    await expect(dialog.get_by_role('button', name='Resume remaining work', exact=True)).to_be_enabled()
    assert len(page.setup.fleet) == 1


async def test_missing_legacy_identity_can_be_reviewed_and_left_unfinished(live):
    page = live
    host = page.setup.host
    bot = page.setup.store.create('Legacy Scout', '', 'claude')
    original = host._log_new(bot.id, {'t': 'msg', 'who': 'you', 'text': 'Old task without conversation identity',
                                      'delivery': 'uncertain', 'delivered': True})
    page.push()
    await page.evaluate("id => DreamBots.act('select',{kind:'bot',id})", bot.id)
    await page.get_by_role('button', name='Review interrupted work', exact=True).click()
    dialog = page.get_by_role('dialog', name='Review interrupted work', exact=True)
    await expect(dialog.get_by_text('Old task without conversation identity', exact=True)).to_be_visible()
    await expect(dialog.get_by_text('Resume unavailable:', exact=False)).to_be_visible()
    await expect(dialog.get_by_role('button', name='Resume remaining work', exact=True)).to_be_disabled()
    leave = dialog.get_by_role('button', name='Leave unfinished', exact=True)
    note = dialog.get_by_role('textbox', name='What should happen next?')
    ack = dialog.get_by_role('checkbox', name='I reviewed possible effects and want to leave this task unfinished.')
    await expect(leave).to_be_disabled()
    await note.fill('Inspected the output. Keep this task unfinished; I will start another task.')
    await expect(leave).to_be_disabled()
    await ack.check()
    page.fail_action = 'recovery-dismiss'
    await leave.click()
    await expect(dialog.get_by_role('alert')).to_contain_text('draft is kept')
    await expect(ack).to_be_checked()
    await expect(note).to_have_value('Inspected the output. Keep this task unfinished; I will start another task.')
    await note.press('Escape')
    await page.get_by_role('button', name='Review interrupted work', exact=True).click()
    await expect(ack).to_be_checked()
    await expect(note).to_have_value('Inspected the output. Keep this task unfinished; I will start another task.')
    for width in (1440, 390):
        await page.set_viewport_size({'width': width, 'height': 900})
        assert await dialog.evaluate('n=>n.scrollWidth<=n.clientWidth+1')
        assert await dialog.locator('.bt-bar').evaluate('''n=>{
            const box=n.getBoundingClientRect();return box.top>=0 && box.bottom<=innerHeight;
        }''')
        await page.screenshot(path=f'/tmp/dream382-recovery-unfinished-{width}.png')
    page.fail_action = None
    await leave.evaluate('n=>{n.click();n.click();}')
    await expect(dialog).to_have_count(0)
    await expect(page.get_by_role('button', name='Review interrupted work', exact=True)).to_have_count(0)
    retained = host._log[bot.id][original['id']]
    assert retained['text'] == 'Old task without conversation identity'
    assert retained['delivery'] == 'uncertain'
    assert page.setup.fleet == []
    requests = [a for a in page.actions if a['type'] == 'recovery-dismiss']
    assert len(requests) == 2  # Failed write followed by one explicit retry.
    assert requests[-1]['p']['id'] == original['id']
    assert requests[-1]['p']['acknowledge_unfinished'] is True
    await host.send(bot.id, 'A separate new task')
    await eventually(lambda: page.setup.fleet and page.setup.fleet[0].prompts)
    assert page.setup.fleet[0].prompts == ['A separate new task']


async def test_unfinished_requires_confirmed_turn_response(live):
    page = live
    _, _, _, dialog = await interrupted(page, legacy=True)
    await dialog.get_by_role('textbox', name='What should happen next?').fill('Keep this unfinished review draft')
    ack = dialog.get_by_role('checkbox', name='I reviewed possible effects and want to leave this task unfinished.')
    await ack.check()
    async def wrong_turn(route):
        if route.request.post_data_json['type'] == 'recovery-dismiss':
            await route.fulfill(status=200, json={'ok': True, 'id': 'wrong-turn', 'dismissed': True})
        else:
            await route.fallback()
    await page.route('**/api/act', wrong_turn)
    await dialog.get_by_role('button', name='Leave unfinished', exact=True).click()
    await expect(dialog.get_by_role('alert')).to_contain_text('did not confirm')
    await expect(ack).to_be_checked()
    await expect(dialog.get_by_role('textbox', name='What should happen next?')).to_have_value('Keep this unfinished review draft')
    assert page.setup.fleet == []
