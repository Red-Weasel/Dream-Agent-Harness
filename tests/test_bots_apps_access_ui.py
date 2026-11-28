"""Apps access UI against isolated ASGI snapshots, without live account grants."""
import copy
from types import SimpleNamespace

import pytest
from playwright.async_api import expect

from test_bots_host import setup, eventually  # noqa: F401
from test_bots_live import live  # noqa: F401
from test_bots_look import browser  # noqa: F401


@pytest.fixture
async def access(live):
    page = live
    bots = [page.setup.store.create(name, '', 'local') for name in ('Research', 'Build', 'Review')]
    bots[0].apps = ['alpha']
    page.setup.store.save_settings(bots[0])
    row = dict(id='alpha', name='Workspace tools', revision='rev-1', configured=True, on=True,
               state='on', about='Local MCP connection', transport='stdio', parent=None,
               editable=True, deletable=True, auth='none', credential_configured=False)
    f = SimpleNamespace(page=page, bots=bots, rows=[row], received=[], fail_bot=None,
                        missing_result=False, after_write=None)
    page.setup.host._apps = lambda: {'servers': f.rows, 'plugins': [], 'skills': 0,
                                    'catalog': [{'id':'gmail','name':'Gmail','description':'Email setup',
                                      'guide':{'message':'Setup instructions','requirements':[],
                                        'documentation_url':'https://example.test/setup',
                                        'alternative':{'message':'Use a provider'},'next_steps':[]}}]}
    def push():
        page.setup.host._apps_cache = None
        page.push()
    f.push = push
    original = page.setup.server.on_act
    async def act(body):
        if body['type'] != 'app-set':
            return await original(body)
        f.received.append(copy.deepcopy(body))
        p, bot_id = body['p'], body['sel']['id']
        if bot_id == f.fail_bot:
            raise ValueError('Fixture refused this bot')
        bot = page.setup.store.get(bot_id)
        if p['value']:
            assert f.rows and f.rows[0]['revision'] == p['expected_revision']
            assert f.rows[0]['state'] == 'on'
        bot.apps = list(dict.fromkeys([*bot.apps, p['id']])) if p['value'] else [a for a in bot.apps if a != p['id']]
        page.setup.store.save_settings(bot)
        if f.after_write:
            f.after_write()
        push()
        return {} if f.missing_result else dict(id=p['id'], bot_id=bot_id, value=p['value'], changed=True)
    page.setup.server.on_act = act
    push()
    await page.evaluate("DreamBots.act('prefs', {view:'apps'})")
    yield f
    page.setup.server.on_act = original


async def open_access(f):
    await f.page.get_by_role('button', name='Bot access for Workspace tools', exact=True).click()
    return f.page.get_by_role('dialog', name='Bot access — Workspace tools', exact=True)


async def capture(page, label):
    for width, height in ((1440, 900), (390, 844)):
        await page.set_viewport_size({'width':width, 'height':height})
        await page.screenshot(path=f'/tmp/dream319-apps-{label}-{width}.png')
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        for surface in await page.locator('dialog[open], .bt-dialog-body:visible').all():
            assert await surface.evaluate('n=>n.scrollWidth<=n.clientWidth+1')


async def test_real_connections_first_and_setup_only_help(access):
    f, page = access, access.page
    await expect(page.get_by_role('button', name='Bot access for Workspace tools')).to_contain_text('1 of 3')
    await expect(page.get_by_role('button', name='Set up Gmail')).to_have_count(0)
    await expect(page.get_by_role('button', name='Gmail setup guide')).to_be_hidden()
    await capture(page, 'connections')
    await page.get_by_text('Google setup guides', exact=True).click()
    await page.get_by_role('button', name='Gmail setup guide').click()
    guide = page.get_by_role('dialog', name='Gmail setup guide', exact=True)
    await expect(guide).to_contain_text('Setup instructions only')
    await expect(guide.get_by_role('button', name='Configure custom MCP')).to_have_count(0)
    assert not f.received


async def test_explicit_save_captures_current_bots_and_selection(access):
    f, page = access, access.page
    d = await open_access(f)
    await expect(d.get_by_role('checkbox', name='Research', exact=True)).to_be_checked()
    assert not f.received
    await d.get_by_role('button', name='Select all', exact=True).click()
    late = page.setup.store.create('Later bot', '', 'local')
    f.push()
    await page.evaluate("id=>{DreamBots.state.sel={kind:'bot',id}}", f.bots[0].id)
    await capture(page, 'access')
    await d.get_by_role('button', name='Save access', exact=True).click()
    await expect(d.get_by_role('status')).to_contain_text('Access saved')
    assert [a['sel']['id'] for a in f.received] == [f.bots[1].id, f.bots[2].id]
    assert all(a['p']['id'] == 'alpha' and a['p']['value'] is True and a['p']['expected_revision'] == 'rev-1' and a['p']['expected_bot_identity'] for a in f.received)
    assert page.setup.store.get(late.id).apps == []
    await expect(d.get_by_role('button', name='Save access', exact=True)).to_be_disabled()
    await page.keyboard.press('Escape')
    await expect(page.get_by_role('button', name='Bot access for Workspace tools')).to_be_focused()


async def test_off_connection_allows_revocation_and_keyboard(access):
    f, page = access, access.page
    f.rows[0].update(on=False, configured=False, state='off'); f.push()
    d = await open_access(f)
    await expect(d.get_by_role('checkbox', name='Build', exact=True)).to_be_disabled()
    await expect(d.get_by_role('button', name='Select all', exact=True)).to_be_disabled()
    await d.get_by_role('button', name='Clear selection', exact=True).click()
    await d.get_by_role('button', name='Save access', exact=True).focus()
    await page.keyboard.press('Tab')
    assert await d.evaluate('n=>n.contains(document.activeElement)')
    await page.keyboard.press('Shift+Tab')
    assert await d.evaluate('n=>n.contains(document.activeElement)')
    await d.get_by_role('button', name='Save access', exact=True).click()
    await expect(d.get_by_role('status')).to_contain_text('Access saved')
    assert [a['p']['value'] for a in f.received] == [False]


@pytest.mark.parametrize('change', ['revision', 'connection-delete', 'bot-delete', 'bot-replaced'])
async def test_stale_source_or_deleted_bot_stops_without_grants(access, change):
    f, page = access, access.page
    d = await open_access(f)
    await d.get_by_role('button', name='Select all', exact=True).click()
    if change == 'revision': f.rows[0]['revision'] = 'new-revision'
    elif change == 'connection-delete': f.rows.clear()
    else:
        page.setup.store.delete(f.bots[1].id)
        if change == 'bot-replaced':
            replacement = page.setup.store.create('Build', '', 'local')
            assert replacement.id == f.bots[1].id
    f.push()
    await d.get_by_role('button', name='Save access', exact=True).click()
    await expect(d.get_by_role('alert')).to_contain_text('Reopen')
    assert not f.received
    await expect(d.get_by_role('checkbox', name='Build', exact=True)).to_be_checked()


async def test_partial_failure_keeps_draft_and_rechecks_before_manual_save(access):
    f, page = access, access.page
    f.fail_bot = f.bots[2].id
    d = await open_access(f)
    await d.get_by_role('button', name='Select all', exact=True).click()
    await d.get_by_role('button', name='Save access', exact=True).click()
    await expect(d.get_by_role('alert')).to_contain_text('1 change confirmed')
    await expect(d.get_by_role('checkbox', name='Review', exact=True)).to_be_checked()
    assert len(f.received) == 2
    await expect(d.get_by_role('button', name='Save access', exact=True)).to_be_disabled()
    f.fail_bot = None
    await d.get_by_role('button', name='Refresh saved access', exact=True).click()
    await d.get_by_role('button', name='Save access', exact=True).click()
    await expect(d.get_by_role('status')).to_contain_text('Access saved')
    assert [a['sel']['id'] for a in f.received] == [f.bots[1].id, f.bots[2].id, f.bots[2].id]


async def test_missing_acknowledgement_never_claims_success_or_replays(access):
    f, page = access, access.page
    f.missing_result = True
    d = await open_access(f)
    await d.get_by_role('button', name='Select all', exact=True).click()
    await d.get_by_role('button', name='Save access', exact=True).click()
    await expect(d.get_by_role('alert')).to_contain_text('could not be confirmed')
    await expect(d).not_to_contain_text('Access saved')
    assert len(f.received) == 1
    await d.get_by_role('button', name='Refresh saved access', exact=True).click()
    f.missing_result = False
    await d.get_by_role('button', name='Save access', exact=True).click()
    await expect(d.get_by_role('status')).to_contain_text('Access saved')
    assert [a['sel']['id'] for a in f.received] == [f.bots[1].id, f.bots[2].id]


async def test_failed_refresh_after_save_stops_batch(access):
    f, page = access, access.page
    d = await open_access(f)
    await d.get_by_role('button', name='Select all', exact=True).click()
    async def unavailable(route):
        await route.fulfill(status=503, json={'error':'Fixture snapshot unavailable'})
    f.after_write = lambda: None
    # Register the failing read only once the first write has reached the fixture.
    original = page.setup.server.on_act
    async def act(body):
        result = await original(body)
        if body['type'] == 'app-set':
            await page.route('**/api/state', unavailable)
        return result
    page.setup.server.on_act = act
    await d.get_by_role('button', name='Save access', exact=True).click()
    await expect(d.get_by_role('alert')).to_contain_text('could not be confirmed')
    await expect(d).not_to_contain_text('Access saved')
    assert len(f.received) == 1
    await expect(d.get_by_role('checkbox', name='Review', exact=True)).to_be_checked()
    await page.unroute('**/api/state', unavailable)


async def test_connection_disabled_after_open_refuses_new_grants(access):
    f, page = access, access.page
    d = await open_access(f)
    await d.get_by_role('button', name='Select all', exact=True).click()
    f.rows[0].update(on=False, configured=False, state='off'); f.push()
    await d.get_by_role('button', name='Save access', exact=True).click()
    await expect(d.get_by_role('alert')).to_contain_text('Connection is off')
    assert not f.received
    await expect(d.get_by_role('checkbox', name='Build', exact=True)).to_be_checked()


async def test_source_changes_mid_batch_stops_remaining_writes(access):
    f, page = access, access.page
    d = await open_access(f)
    await d.get_by_role('button', name='Select all', exact=True).click()
    f.after_write = lambda: f.rows[0].update(revision='replacement')
    await d.get_by_role('button', name='Save access', exact=True).click()
    await expect(d.get_by_role('alert')).to_contain_text('Reopen')
    assert len(f.received) == 1
    await expect(d).not_to_contain_text('Access saved')


async def test_empty_bot_list_has_no_grant_actions(access):
    f, page = access, access.page
    for bot in f.bots: page.setup.store.delete(bot.id)
    f.push()
    d = await open_access(f)
    await expect(d).to_contain_text('No bots yet')
    await expect(d.get_by_role('button', name='Select all', exact=True)).to_be_disabled()
    await expect(d.get_by_role('button', name='Save access', exact=True)).to_be_disabled()
    assert not f.received
